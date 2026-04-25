<#
.SYNOPSIS
    Resolves ARM template variable expressions to their actual values.

.DESCRIPTION
    Takes a compiled ARM JSON file and replaces ARM expression strings with their
    actual resolved values from the variables section. Supports:
      - [variables('name').prop.prop...]
      - [variables('name')]
      - [union(arr1, arr2, ...)]
      - [createArray(e1, e2, ...)]
      - Nested combinations of the above
    Expressions that cannot be resolved (format, environment(), parameters(), etc.)
    are left unchanged as ARM expression strings.

.EXAMPLE
    .\Resolve-ArmVariables.ps1 -InputJson c:\temp\after.json -OutputJson c:\temp\after-resolved.json
#>
param(
    [Parameter(Mandatory)]
    [string]$InputJson,

    [Parameter(Mandatory)]
    [string]$OutputJson
)

$json = Get-Content $InputJson -Raw | ConvertFrom-Json -Depth 100

# Build a flat hashtable of variable name -> value
$vars = @{}
if ($json.variables) {
    $json.variables.PSObject.Properties | ForEach-Object {
        $vars[$_.Name] = $_.Value
    }
}

# Cache for lazily-resolved variable values (handles vars whose value is itself an ARM expression)
$varCache = @{}

# Resolve a variable by name, lazily evaluating its value if it's an ARM expression
function Get-ResolvedVar([string]$name) {
    if ($varCache.ContainsKey($name)) { return $varCache[$name] }
    if (-not $vars.ContainsKey($name)) { return $null }
    $raw = $vars[$name]
    $resolved = if ($raw -is [string] -and $raw -match "^\[(.+)\]$") {
        Eval-ArmExpr $Matches[1].Trim()
    } else { $raw }
    $varCache[$name] = $resolved
    return $resolved
}

# Navigate a PSCustomObject using an array of property name strings
function Get-NestedValue {
    param(
        $obj,
        [string[]]$path
    )
    $current = $obj
    foreach ($key in $path) {
        if ($null -eq $current) { return $null }
        if ($current -is [System.Management.Automation.PSCustomObject]) {
            $prop = $current.PSObject.Properties[$key]
            if ($null -eq $prop) { return $null }
            $current = $prop.Value
        } elseif ($current -is [hashtable]) {
            $current = $current[$key]
        } else {
            return $null
        }
    }
    return $current
}

# Attempt to resolve a single ARM expression string.
# Returns the resolved value (string/array/object) or the original string unchanged.
function Resolve-Expression {
    param([string]$expr)

    # Only process ARM expressions wrapped in [ ]
    if ($expr -match "^\[(.+)\]$") {
        $inner = $Matches[1].Trim()
        $result = Eval-ArmExpr $inner
        # If still the same unresolved string, return original (preserving [ ] wrapper)
        if ($result -is [string] -and $result -eq $inner) {
            return $expr
        }
        return $result
    }

    return $expr
}

# Split a comma-separated argument list, respecting nested parentheses
function Split-ExprArgs([string]$str) {
    $result = [System.Collections.Generic.List[string]]::new()
    $depth = 0
    $current = [System.Text.StringBuilder]::new()
    foreach ($char in $str.ToCharArray()) {
        if     ($char -eq '(') { $depth++; [void]$current.Append($char) }
        elseif ($char -eq ')') { $depth--; [void]$current.Append($char) }
        elseif ($char -eq ',' -and $depth -eq 0) {
            $result.Add($current.ToString().Trim())
            [void]$current.Clear()
        }
        else { [void]$current.Append($char) }
    }
    $last = $current.ToString().Trim()
    if ($last -ne '') { $result.Add($last) }
    return $result
}

# Extract the content between the outer parentheses of a function call
function Get-FuncArgsString([string]$expr) {
    $start = $expr.IndexOf('(')
    if ($start -eq -1) { return $null }
    $depth = 0
    for ($i = $start; $i -lt $expr.Length; $i++) {
        if ($expr[$i] -eq '(') { $depth++ }
        elseif ($expr[$i] -eq ')') {
            $depth--
            if ($depth -eq 0) { return $expr.Substring($start + 1, $i - $start - 1) }
        }
    }
    return $null
}

# Evaluate a single ARM sub-expression (no outer [ ] brackets)
function Eval-ArmExpr([string]$expr) {
    $expr = $expr.Trim()

    # variables('name') or variables('name').prop.prop...
    if ($expr -match "^variables\('([^']+)'\)((?:\.[a-zA-Z0-9_\$#]+)*)$") {
        $varName  = $Matches[1]
        $propPath = $Matches[2]
        $varVal = Get-ResolvedVar $varName
        if ($null -eq $varVal) { return $expr }
        if ($propPath -eq '') { return $varVal }
        $parts = $propPath.TrimStart('.') -split '\.'
        $val = Get-NestedValue $varVal $parts
        if ($null -eq $val) { return $expr }
        return $val
    }

    # createArray(e1, e2, ...) — builds an array from evaluated arguments
    if ($expr -match "^createArray\(") {
        $argsStr = Get-FuncArgsString $expr
        if ($null -eq $argsStr) { return $expr }
        $argList = Split-ExprArgs $argsStr
        $result  = [System.Collections.Generic.List[object]]::new()
        foreach ($a in $argList) {
            $v = Eval-ArmExpr $a
            if ($v -is [System.Object[]] -or $v -is [array]) { foreach ($item in $v) { $result.Add($item) } }
            else { $result.Add($v) }
        }
        return ,$result.ToArray()
    }

    # concat(e1, e2, ...) — concatenates arrays (no deduplication)
    if ($expr -match "^concat\(") {
        $argsStr = Get-FuncArgsString $expr
        if ($null -eq $argsStr) { return $expr }
        $argList = Split-ExprArgs $argsStr
        $result  = [System.Collections.Generic.List[object]]::new()
        foreach ($a in $argList) {
            $v = Eval-ArmExpr $a
            if ($v -is [System.Object[]] -or $v -is [array]) { foreach ($item in $v) { $result.Add($item) } }
            else { $result.Add($v) }
        }
        return ,$result.ToArray()
    }

    # union(arr1, arr2, ...) — merges arrays, preserving order, removing duplicates
    if ($expr -match "^union\(") {
        $argsStr = Get-FuncArgsString $expr
        if ($null -eq $argsStr) { return $expr }
        $argList = Split-ExprArgs $argsStr
        $seen    = [System.Collections.Generic.HashSet[string]]::new()
        $result  = [System.Collections.Generic.List[object]]::new()
        foreach ($a in $argList) {
            $v = Eval-ArmExpr $a
            $items = if ($v -is [System.Object[]] -or $v -is [array]) { $v }
                     elseif ($v -is [string]) { @($v) }
                     else { @($v) }
            foreach ($item in $items) {
                $key = "$item"
                if ($seen.Add($key)) { $result.Add($item) }
            }
        }
        return ,$result.ToArray()
    }

    # string literal 'value'
    if ($expr -match "^'([^']*)'$") { return $Matches[1] }

    # Unrecognised expression — return as-is so the caller preserves the [ ] wrapper
    return $expr
}

# Recursively walk every value in the document and resolve what we can
function Resolve-Value {
    param($value)

    if ($value -is [string]) {
        return Resolve-Expression $value
    }
    elseif ($value -is [System.Object[]] -or $value -is [array]) {
        return @($value | ForEach-Object { Resolve-Value $_ })
    }
    elseif ($value -is [System.Management.Automation.PSCustomObject]) {
        $newObj = [ordered]@{}
        $value.PSObject.Properties | ForEach-Object {
            $newObj[$_.Name] = Resolve-Value $_.Value
        }
        return [PSCustomObject]$newObj
    }
    else {
        return $value
    }
}

Write-Host "Resolving variable expressions in: $InputJson"
$resolved = Resolve-Value $json

# Normalize: ARM languageVersion 2.0 emits resources as an object keyed by resource name.
# Convert it to an array so downstream scripts can use consistent .resources[] access.
if ($resolved.languageVersion -eq '2.0' -and $null -ne $resolved.resources) {
    $resourcesArray = @($resolved.resources.PSObject.Properties | ForEach-Object { $_.Value })
    $resolvedOrdered = [ordered]@{}
    $resolved.PSObject.Properties | ForEach-Object {
        if ($_.Name -eq 'resources') {
            $resolvedOrdered['resources'] = $resourcesArray
        } else {
            $resolvedOrdered[$_.Name] = $_.Value
        }
    }
    $resolved = [PSCustomObject]$resolvedOrdered
}

$resolved | ConvertTo-Json -Depth 100 | Set-Content $OutputJson -Encoding UTF8
Write-Host "Done. Output written to: $OutputJson"
