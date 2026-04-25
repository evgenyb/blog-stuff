#!/usr/bin/env python3
"""
Resolve ARM template variables() and parameters() references to their actual values.

Bicep-compiled ARM JSON uses symbolic references like [variables('name')] and
[parameters('name')] instead of inlined values, making diff-based comparison of
refactored templates impossible. This script resolves those references so two
templates that produce identical infrastructure produce identical output.

Usage:
    python resolve_arm.py before.json > before_resolved.json
    python resolve_arm.py after.json  > after_resolved.json
    diff before_resolved.json after_resolved.json

    # Or pipe:
    az bicep build --file main.bicep --stdout | python resolve_arm.py - > resolved.json
"""

import json
import re
import sys
import copy
from pathlib import Path


class ArmResolver:
    def __init__(self, template: dict):
        self.template = template
        self.params = self._extract_params()
        self.variables = self._resolve_variables()

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    def _extract_params(self) -> dict:
        """Build a name→value map from the parameters section.

        Parameters with a defaultValue use that value.
        Parameters without one get a placeholder so they still cancel out
        symmetrically when comparing two versions of the same template.
        """
        result = {}
        for name, defn in self.template.get("parameters", {}).items():
            if isinstance(defn, dict) and "defaultValue" in defn:
                result[name] = defn["defaultValue"]
            else:
                result[name] = f"<{name}>"
        return result

    def _resolve_variables(self) -> dict:
        """Resolve variables, iterating until stable to handle cross-references."""
        resolved = dict(self.template.get("variables", {}))

        for _ in range(30):
            changed = False
            for name in list(resolved.keys()):
                new_val = self._resolve_node(resolved[name], resolved)
                if new_val != resolved[name]:
                    resolved[name] = new_val
                    changed = True
            if not changed:
                break

        return resolved

    # ------------------------------------------------------------------
    # Core recursive resolver
    # ------------------------------------------------------------------

    def _resolve_node(self, value, variables=None):
        """Recursively resolve ARM expressions in any JSON value."""
        vars_ctx = variables if variables is not None else self.variables

        if isinstance(value, str):
            return self._resolve_string(value, vars_ctx)
        if isinstance(value, dict):
            return {k: self._resolve_node(v, vars_ctx) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve_node(item, vars_ctx) for item in value]
        return value

    # ------------------------------------------------------------------
    # String / expression resolution
    # ------------------------------------------------------------------

    def _resolve_string(self, s: str, variables: dict):
        """Resolve a single string value that may be an ARM expression."""
        if not self._is_expression(s):
            return s

        inner = s[1:-1].strip()

        # [variables('name')] → value
        m = re.fullmatch(r"variables\('([^']+)'\)", inner)
        if m:
            name = m.group(1)
            if name in variables:
                return variables[name]

        # [parameters('name')] → value
        m = re.fullmatch(r"parameters\('([^']+)'\)", inner)
        if m:
            name = m.group(1)
            if name in self.params:
                return self.params[name]

        # [variables('name').prop[0]['key'].sub …] → value via path traversal
        m = re.fullmatch(r"variables\('([^']+)'\)((?:\.[a-zA-Z_][a-zA-Z0-9_]*|\[\d+\]|\['[^']+'\])+)", inner)
        if m:
            name, path = m.group(1), m.group(2)
            if name in variables:
                traversed = self._access_path(variables[name], path)
                if traversed is not None:
                    return traversed

        # [parameters('name').prop['key'] …] → value via path traversal
        m = re.fullmatch(r"parameters\('([^']+)'\)((?:\.[a-zA-Z_][a-zA-Z0-9_]*|\[\d+\]|\['[^']+'\])+)", inner)
        if m:
            name, path = m.group(1), m.group(2)
            if name in self.params:
                traversed = self._access_path(self.params[name], path)
                if traversed is not None:
                    return traversed

        # Try full recursive evaluation first (handles arrays, createArray, union, etc.)
        result = self._eval_expr(inner, variables)
        if result is not None:
            return result

        # Fallback: substitute inline scalars, then evaluate concat/format on strings
        substituted = self._substitute_inline(s, variables)
        evaluated = self._try_evaluate(substituted)
        return evaluated

    def _is_expression(self, s: str) -> bool:
        return s.startswith("[") and s.endswith("]") and not s.startswith("[[")

    def _access_path(self, value, path: str):
        """Traverse a dotted/indexed path like '.prop1[0].prop2' on a Python value.

        Tokens are processed in document order so mixed paths like .Foo[0].Bar
        work correctly.
        """
        for prop, idx_str, str_key in re.findall(r'\.([a-zA-Z_][a-zA-Z0-9_]*)|\[(\d+)\]|\[\'([^\']+)\'\]', path):
            if prop:
                if isinstance(value, dict) and prop in value:
                    value = value[prop]
                else:
                    return None
            elif idx_str:
                idx = int(idx_str)
                if isinstance(value, list) and idx < len(value):
                    value = value[idx]
                else:
                    return None
            else:  # str_key
                if isinstance(value, dict) and str_key in value:
                    value = value[str_key]
                else:
                    return None
        return value

    # ------------------------------------------------------------------
    # Argument parser and recursive expression evaluator
    # ------------------------------------------------------------------

    def _parse_args(self, args_str: str) -> list:
        """Split comma-separated ARM function arguments, respecting nesting.

        Handles nested parentheses and single-quoted strings so that a comma
        inside createArray('a','b') is not treated as an argument separator
        of the outer function call.
        """
        args = []
        depth = 0
        in_string = False
        current = []
        for ch in args_str:
            if in_string:
                current.append(ch)
                if ch == "'":
                    in_string = False
            elif ch == "'":
                in_string = True
                current.append(ch)
            elif ch == '(':
                depth += 1
                current.append(ch)
            elif ch == ')':
                depth -= 1
                current.append(ch)
            elif ch == ',' and depth == 0:
                args.append(''.join(current).strip())
                current = []
            else:
                current.append(ch)
        if current:
            args.append(''.join(current).strip())
        return [a for a in args if a]

    def _eval_expr(self, inner: str, variables: dict, lambda_ctx: dict = None):
        """Evaluate the inner text of an ARM expression to a Python value.

        Returns a Python value (str, int, float, bool, list, dict) when the
        expression can be fully evaluated, or ``None`` when it cannot.

        Parameters
        ----------
        inner:
            The expression text *without* the surrounding ``[`` / ``]``.
        variables:
            The current variable resolution context (may be mid-resolution
            during the iterative variable-resolution phase).
        lambda_ctx:
            Optional dict of lambda-variable bindings introduced by a
            surrounding ``map()`` / ``filter()`` call.
        """
        inner = inner.strip()
        lctx = lambda_ctx or {}

        # String literal
        m = re.fullmatch(r"'([^']*)'", inner)
        if m:
            return m.group(1)

        # Boolean / null
        if inner == 'true':
            return True
        if inner == 'false':
            return False
        if inner == 'null':
            return None

        # Numeric literal
        m = re.fullmatch(r'-?\d+(?:\.\d+)?', inner)
        if m:
            return float(inner) if '.' in inner else int(inner)

        _PATH = r"((?:\.[a-zA-Z_][a-zA-Z0-9_]*|\[\d+\]|\['[^']+'\])*)"

        # lambdaVariables('name') or lambdaVariables('name').prop...
        m = re.fullmatch(r"lambdaVariables\('([^']+)'\)" + _PATH, inner)
        if m:
            name, path = m.group(1), m.group(2)
            if name not in lctx:
                return None
            val = lctx[name]
            return self._access_path(val, path) if path else val

        # variables('name') or variables('name').prop[0]...
        m = re.fullmatch(r"variables\('([^']+)'\)" + _PATH, inner)
        if m:
            name, path = m.group(1), m.group(2)
            if name not in variables:
                return None
            val = variables[name]
            return self._access_path(val, path) if path else val

        # parameters('name') or parameters('name').prop[0]...
        m = re.fullmatch(r"parameters\('([^']+)'\)" + _PATH, inner)
        if m:
            name, path = m.group(1), m.group(2)
            if name not in self.params:
                return None
            val = self.params[name]
            return self._access_path(val, path) if path else val

        # Function call: funcName(args...)
        func_m = re.match(r'^([a-zA-Z_][a-zA-Z0-9_]*)\(', inner)
        if func_m and inner.endswith(')'):
            func_name = func_m.group(1)
            args_str = inner[len(func_name) + 1:-1]
            args = self._parse_args(args_str)

            def ev(expr):
                return self._eval_expr(expr, variables, lctx)

            if func_name == 'createArray':
                evaluated = [ev(a) for a in args]
                if any(v is None and a.strip() not in ('null',) for v, a in zip(evaluated, args)):
                    return None
                return evaluated

            if func_name == 'concat':
                evaluated = [ev(a) for a in args]
                if any(v is None for v in evaluated):
                    return None
                if all(isinstance(v, str) for v in evaluated):
                    return ''.join(evaluated)
                result = []
                for v in evaluated:
                    if isinstance(v, list):
                        result.extend(v)
                    else:
                        result.append(v)
                return result

            if func_name == 'union':
                evaluated = [ev(a) for a in args]
                if any(v is None for v in evaluated):
                    return None
                result = []
                seen: set = set()
                for v in evaluated:
                    items = v if isinstance(v, list) else [v]
                    for item in items:
                        key = json.dumps(item, sort_keys=True)
                        if key not in seen:
                            seen.add(key)
                            result.append(item)
                return result

            if func_name == 'format':
                evaluated = [ev(a) for a in args]
                if any(v is None for v in evaluated):
                    return None
                if args and isinstance(evaluated[0], str):
                    fmt = evaluated[0]
                    fmt_args = evaluated[1:]
                    try:
                        return re.sub(r'\{(\d+)\}', lambda x: str(fmt_args[int(x.group(1))]), fmt)
                    except (IndexError, ValueError):
                        return None

            if func_name == 'map' and len(args) == 2:
                array_val = ev(args[0])
                if not isinstance(array_val, list):
                    return None
                # Parse lambda('paramName', bodyExpr)
                lam = args[1].strip()
                lam_m = re.match(r'^lambda\(', lam)
                if lam_m and lam.endswith(')'):
                    lam_args = self._parse_args(lam[len('lambda('):-1])
                    if len(lam_args) >= 2:
                        pm = re.fullmatch(r"'([^']+)'", lam_args[0].strip())
                        if pm:
                            param_name = pm.group(1)
                            body = ', '.join(lam_args[1:])
                            result = []
                            for item in array_val:
                                new_lctx = {**lctx, param_name: item}
                                val = self._eval_expr(body, variables, new_lctx)
                                if val is None:
                                    return None
                                result.append(val)
                            return result

        return None

    def _substitute_inline(self, s: str, variables: dict) -> str:
        """Replace variables() and parameters() calls inside a complex expression.

        Handles both plain ``variables('name')`` and path-traversal forms like
        ``variables('name').prop['key'][0]``.  Only substitutes scalar values
        (string, int, float, bool). Arrays and objects are left unresolved so
        the outer ARM expression string remains valid.
        """

        def sub_var(m):
            name = m.group(1)
            path = m.group(2)
            val = variables.get(name)
            if val is None:
                return m.group(0)
            if path:
                val = self._access_path(val, path)
            if val is None or isinstance(val, (dict, list)):
                return m.group(0)
            return self._to_arm_literal(val)

        def sub_param(m):
            name = m.group(1)
            path = m.group(2)
            val = self.params.get(name)
            if val is None:
                return m.group(0)
            if path:
                val = self._access_path(val, path)
            if val is None or isinstance(val, (dict, list)):
                return m.group(0)
            return self._to_arm_literal(val)

        _PATH = r"((?:\.[a-zA-Z_][a-zA-Z0-9_]*|\[\d+\]|\['[^']+'\])*)"
        result = re.sub(r"variables\('([^']+)'\)" + _PATH, sub_var, s)
        result = re.sub(r"parameters\('([^']+)'\)" + _PATH, sub_param, result)
        return result

    # ------------------------------------------------------------------
    # Optional ARM function evaluation (concat / format on string literals)
    # ------------------------------------------------------------------

    def _try_evaluate(self, s: str) -> str:
        """Attempt to evaluate concat() and format() when all args are literals."""
        if not self._is_expression(s):
            return s

        inner = s[1:-1].strip()
        changed = True
        while changed:
            changed = False
            new_inner = self._eval_concat(inner)
            if new_inner != inner:
                inner = new_inner
                changed = True
            new_inner = self._eval_format(inner)
            if new_inner != inner:
                inner = new_inner
                changed = True

        result = f"[{inner}]"
        # Unwrap a bare string literal: ['value'] → value
        m = re.fullmatch(r"\['([^']*)'\]", result)
        if m:
            return m.group(1)
        return result

    def _eval_concat(self, inner: str) -> str:
        """Evaluate concat('a', 'b', ...) → 'ab...' when all args are string literals."""
        m = re.fullmatch(r"concat\(((?:'[^']*'(?:,\s*)?)+)\)", inner)
        if not m:
            return inner
        args = re.findall(r"'([^']*)'", m.group(1))
        return f"'{''.join(args)}'"

    def _eval_format(self, inner: str) -> str:
        """Evaluate format('{0}-{1}', 'a', 'b') → 'a-b' when all args are string literals."""
        m = re.fullmatch(r"format\('([^']+)'((?:,\s*'[^']*')+)\)", inner)
        if not m:
            return inner
        fmt = m.group(1)
        args = re.findall(r"'([^']*)'", m.group(2))
        try:
            # ARM uses {0}, {1} … positional placeholders
            result = re.sub(r"\{(\d+)\}", lambda x: args[int(x.group(1))], fmt)
            return f"'{result}'"
        except (IndexError, ValueError):
            return inner

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _to_arm_literal(self, value) -> str:
        """Convert a Python value to its ARM expression literal representation."""
        if isinstance(value, str):
            return f"'{value}'"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, (dict, list)):
            return json.dumps(value, separators=(",", ":"))
        return str(value)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def resolve(self) -> dict:
        """Return a deep copy of the template with all resolvable references replaced."""
        result = copy.deepcopy(self.template)

        if "variables" in result:
            result["variables"] = self.variables

        for section in ("resources", "outputs"):
            if section in result:
                result[section] = self._resolve_node(result[section])

        return result


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0 if "-h" in sys.argv or "--help" in sys.argv else 1)

    input_arg = sys.argv[1]
    output_arg = sys.argv[2] if len(sys.argv) > 2 else None

    if input_arg == "-":
        template = json.load(sys.stdin)
    else:
        template = json.loads(Path(input_arg).read_text())

    resolved = ArmResolver(template).resolve()
    output = json.dumps(resolved, indent=2)

    if output_arg:
        Path(output_arg).write_text(output)
        print(f"Resolved: {input_arg} → {output_arg}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
