[CmdletBinding()]
param(
    [string]$Root,
    [switch]$SelfTest,
    [string[]]$ProbeJson = @(),
    [string]$TestPayload = 'known bad hash test payload',
    [string]$TestExpectedHash = '0000000000000000000000000000000000000000000000000000000000000000'
)
$ErrorActionPreference = 'Stop'

$manifestPath = Join-Path $PSScriptRoot 'runtime.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw "Pinned runtime manifest missing: $manifestPath" }
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.schema_version -ne 1) { throw 'Unsupported pinned runtime manifest schema.' }
$script:runtime = $manifest.runtime
if (-not $script:runtime.installer_url -or -not $script:runtime.installer_sha256 -or -not $script:runtime.authenticode_signer_subject_contains) { throw 'Pinned runtime manifest is incomplete.' }
foreach ($versionText in @([string]$script:runtime.minimum_compatible_version, [string]$script:runtime.maximum_compatible_version_exclusive, [string]$script:runtime.python_version)) {
    if ($versionText -notmatch '^\d+\.\d+\.\d+$') { throw 'Pinned runtime manifest versions must use three numeric components.' }
}
try {
    $script:minimumRuntimeVersion = [version]([string]$script:runtime.minimum_compatible_version)
    $script:maximumRuntimeVersion = [version]([string]$script:runtime.maximum_compatible_version_exclusive)
    $script:pinnedRuntimeVersion = [version]([string]$script:runtime.python_version)
} catch { throw 'Pinned runtime manifest has invalid Python compatibility versions.' }
if ($script:minimumRuntimeVersion -ge $script:maximumRuntimeVersion -or
    $script:pinnedRuntimeVersion -lt $script:minimumRuntimeVersion -or
    $script:pinnedRuntimeVersion -ge $script:maximumRuntimeVersion -or
    $script:minimumRuntimeVersion.Major -ne $script:maximumRuntimeVersion.Major) {
    throw 'Pinned runtime manifest has inconsistent Python compatibility versions.'
}
$stdlibImportsValue = $script:runtime.required_stdlib_imports
if ($null -eq $stdlibImportsValue -or $stdlibImportsValue -isnot [System.Array] -or $stdlibImportsValue.Count -eq 0) { throw 'Pinned runtime manifest has no required standard-library imports.' }
$script:requiredStdlibImports = @($stdlibImportsValue)
foreach ($moduleName in $script:requiredStdlibImports) {
    if ($moduleName -isnot [string] -or [string]::IsNullOrWhiteSpace($moduleName) -or $moduleName -notmatch '^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$') {
        throw 'Pinned runtime manifest contains an invalid standard-library import name.'
    }
}
$script:minimumRuntimeVersionText = [string]$script:runtime.minimum_compatible_version
$script:maximumRuntimeVersionText = [string]$script:runtime.maximum_compatible_version_exclusive
$script:pinnedRuntimeVersionText = [string]$script:runtime.python_version
$script:runtimeRangeLabel = "Python $($script:minimumRuntimeVersionText)–<$($script:maximumRuntimeVersionText)"
$script:stdlibImportLabel = $script:requiredStdlibImports -join ', '
$script:pythonLauncherVersions = @()
for ($minor = $script:maximumRuntimeVersion.Minor; $minor -ge $script:minimumRuntimeVersion.Minor; $minor--) {
    $seriesVersion = [version]::Parse("$($script:minimumRuntimeVersion.Major).$minor.0")
    if ($seriesVersion -ge $script:minimumRuntimeVersion -and $seriesVersion -lt $script:maximumRuntimeVersion) {
        $script:pythonLauncherVersions += "$($script:minimumRuntimeVersion.Major).$minor"
    }
}
if ($script:pythonLauncherVersions.Count -eq 0) { throw 'Pinned runtime manifest has no Python Launcher versions in its compatibility range.' }
$importsJson = ConvertTo-Json -InputObject $script:requiredStdlibImports -Compress
$pythonImportsLiteral = ConvertTo-Json -InputObject $importsJson -Compress
$script:probeCode = 'import importlib,json,sys; [importlib.import_module(name) for name in json.loads(' + $pythonImportsLiteral + ')]; print(json.dumps({"imports_ok":True,"version":"%d.%d.%d"%sys.version_info[:3],"executable":sys.executable}))'

function Get-ProbeJson([bool]$ImportsOk, [string]$Version, [string]$Executable) {
    return (ConvertTo-Json -Compress @{ imports_ok=$ImportsOk; version=$Version; executable=$Executable })
}

function Quote-WinArg([string]$Value) {
    if ($null -eq $Value) { return '""' }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $slashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq [char]92) { $slashes++; continue }
        if ($ch -eq [char]34) {
            if ($slashes -gt 0) { [void]$sb.Append(('\' * (2 * $slashes))) }
            [void]$sb.Append('\"')
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) { [void]$sb.Append(('\' * $slashes)); $slashes = 0 }
        [void]$sb.Append($ch)
    }
    if ($slashes -gt 0) { [void]$sb.Append(('\' * (2 * $slashes))) }
    [void]$sb.Append('"')
    return $sb.ToString()
}
function Join-WinArgs([string[]]$Values) {
    return (($Values | ForEach-Object { Quote-WinArg ([string]$_) }) -join ' ')
}
function Convert-ProbeJson([string]$Json) {
    try { $o = ConvertFrom-Json -InputObject $Json } catch { return $null }
    if ($o.imports_ok -ne $true -or [string]::IsNullOrWhiteSpace([string]$o.version) -or [string]::IsNullOrWhiteSpace([string]$o.executable)) { return $null }
    try { $v = [version]([string]$o.version) } catch { return $null }
    if ($v -lt $script:minimumRuntimeVersion -or $v -ge $script:maximumRuntimeVersion) { return $null }
    return [pscustomobject]@{ Version = $v; Executable = [string]$o.executable }
}
function Test-HashText([string]$Actual, [string]$Expected) {
    if ($Expected -notmatch '^[0-9a-fA-F]{64}$') { return $false }
    return ($Actual -ieq $Expected)
}
function Invoke-SelfTest {
    $samples = $ProbeJson
    $hasCustomSamples = $samples -and $samples.Count -gt 0
    if (-not $hasCustomSamples) {
        $samples = @(
            (Get-ProbeJson $true $script:minimumRuntimeVersionText 'C:\Fake\minimum.exe'),
            (Get-ProbeJson $true $script:maximumRuntimeVersionText 'C:\Fake\new.exe'),
            (Get-ProbeJson $false $script:pinnedRuntimeVersionText 'C:\Fake\no-imports.exe')
        )
        if ($script:pinnedRuntimeVersion -ne $script:minimumRuntimeVersion) {
            $samples += Get-ProbeJson $true $script:pinnedRuntimeVersionText 'C:\Fake Runtime\python.exe'
        }
        $expectedCount = if ($script:pinnedRuntimeVersion -eq $script:minimumRuntimeVersion) { 1 } else { 2 }
    } else {
        $expectedCount = 1
    }
    $accepted = @($samples | ForEach-Object { Convert-ProbeJson $_ } | Where-Object { $null -ne $_ })
    if ($accepted.Count -ne $expectedCount -or -not ($accepted | Where-Object { $_.Version -eq $script:pinnedRuntimeVersion -and $_.Executable -like '*python.exe' })) { throw 'Probe/version self-test failed.' }
    if (-not $hasCustomSamples -and -not ($accepted | Where-Object { $_.Version -eq $script:minimumRuntimeVersion })) { throw 'Minimum-version self-test failed.' }
    if (Convert-ProbeJson (Get-ProbeJson $true $script:maximumRuntimeVersionText 'C:\Fake\new.exe')) { throw 'Exclusive maximum-version self-test failed.' }
    if (Convert-ProbeJson (Get-ProbeJson $false $script:pinnedRuntimeVersionText 'C:\Fake\no-imports.exe')) { throw 'Required-import self-test failed.' }
    $quoted = Quote-WinArg 'C:\Program Files\YunTrail\python.exe'
    if ($quoted -ne '"C:\Program Files\YunTrail\python.exe"') { throw "Argument quoting self-test failed: $quoted" }
    $bytes = [Text.Encoding]::UTF8.GetBytes($TestPayload)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant() } finally { $sha.Dispose() }
    if (Test-HashText $actual $TestExpectedHash) { throw 'Known-bad hash self-test failed: mismatch was accepted.' }
    Write-Output 'Self-test passed: version bounds/import gate, Windows path quoting, and bad-hash rejection.'
}
if ($SelfTest) { Invoke-SelfTest; exit 0 }

$runtime = $script:runtime
if (-not $Root) { $Root = Join-Path $PSScriptRoot '..' }
$Root = [IO.Path]::GetFullPath($Root)
if (-not (Test-Path -LiteralPath (Join-Path $Root 'launcher\start.py'))) {
    $core = Join-Path $Root 'core'
    if (Test-Path -LiteralPath (Join-Path $core 'launcher\start.py')) { $Root = $core }
}
$Root = [IO.Path]::GetFullPath($Root)
$scriptPath = Join-Path $Root 'launcher\start.py'

function Test-ProbeRecord([string]$Json) { return (Convert-ProbeJson $Json) }
function Invoke-PythonProbe([string]$Launcher, [string[]]$Prefix = @()) {
    try {
        $args = @(); $args += $Prefix; $args += @('-I','-c',$script:probeCode)
        $psi = New-Object Diagnostics.ProcessStartInfo
        $psi.FileName = $Launcher; $psi.Arguments = Join-WinArgs $args
        $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
        $p = New-Object Diagnostics.Process; $p.StartInfo = $psi
        if (-not $p.Start()) { return $null }
        $outTask = $p.StandardOutput.ReadToEndAsync(); $errTask = $p.StandardError.ReadToEndAsync()
        if (-not $p.WaitForExit(12000)) { try { $p.Kill() } catch {}; return $null }
        $outTask.Wait(); $errTask.Wait()
        if ($p.ExitCode -ne 0) { return $null }
        $line = (($outTask.Result -split "`r?`n") | Where-Object { $_.Trim() } | Select-Object -Last 1)
        if (-not $line) { return $null }
        $record = Convert-ProbeJson $line
        if ($record -and (Test-Path -LiteralPath $record.Executable -PathType Leaf)) { return $record }
    } catch { return $null }
    return $null
}
function Get-RegistryPythonCandidates {
    $specs = @(
        @{ Key = [Microsoft.Win32.Registry]::CurrentUser; Path = 'Software\Python\PythonCore' },
        @{ Key = [Microsoft.Win32.Registry]::LocalMachine; Path = 'SOFTWARE\Python\PythonCore' },
        @{ Key = [Microsoft.Win32.Registry]::LocalMachine; Path = 'SOFTWARE\WOW6432Node\Python\PythonCore' }
    )
    foreach ($spec in $specs) {
        $base = $null
        try {
            $base = $spec.Key.OpenSubKey($spec.Path)
            if ($base) {
                foreach ($name in $base.GetSubKeyNames()) {
                    $ip = $null
                    try {
                        $ip = $base.OpenSubKey("$name\InstallPath")
                        if ($ip) {
                            $exe = [string]$ip.GetValue('ExecutablePath')
                            if (-not $exe) { $exe = Join-Path ([string]$ip.GetValue('')) 'python.exe' }
                            if ($exe -and (Test-Path -LiteralPath $exe -PathType Leaf)) { [pscustomobject]@{ Launcher = $exe; Prefix = @() } }
                        }
                    } finally { if ($ip) { $ip.Dispose() } }
                }
            }
        } catch { } finally { if ($base) { $base.Dispose() } }
    }
}
function Get-PythonCandidates {
    $seen = @{}
    $items = New-Object System.Collections.Generic.List[object]
    $direct = @(
        (Join-Path $Root '.launcher\runtime-venv\Scripts\python.exe'),
        (Join-Path $Root '.launcher\python\python.exe')
    )
    foreach ($p in $direct) { if (Test-Path -LiteralPath $p -PathType Leaf) { $items.Add([pscustomobject]@{ Launcher=$p; Prefix=@() }) } }
    $py = Get-Command 'py.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) { foreach ($v in $script:pythonLauncherVersions) { $items.Add([pscustomobject]@{ Launcher=$py.Source; Prefix=@("-$v") }) } }
    foreach ($cmd in @('python.exe','python3.exe')) {
        $found = Get-Command $cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $items.Add([pscustomobject]@{ Launcher=$found.Source; Prefix=@() }) }
    }
    foreach ($entry in Get-RegistryPythonCandidates) { $items.Add($entry) }
    foreach ($item in $items) {
        $key = ([string]$item.Launcher).ToLowerInvariant() + '|' + ($item.Prefix -join ' ')
        if (-not $seen.ContainsKey($key)) { $seen[$key] = $true; $item }
    }
}
function Find-CompatiblePython {
    foreach ($candidate in Get-PythonCandidates) {
        $r = Invoke-PythonProbe -Launcher $candidate.Launcher -Prefix $candidate.Prefix
        if ($r) { return $r }
    }
    return $null
}
function Test-Installer([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return [pscustomobject]@{ Ok=$false; Reason='missing' } }
    try { $hash = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() } catch { return [pscustomobject]@{ Ok=$false; Reason='hash' } }
    if (-not (Test-HashText $hash ([string]$runtime.installer_sha256))) { return [pscustomobject]@{ Ok=$false; Reason='checksum' } }
    try { $sig = Get-AuthenticodeSignature -LiteralPath $Path } catch { return [pscustomobject]@{ Ok=$false; Reason='signature' } }
    if ([string]$sig.Status -ne [string]$runtime.authenticode_required_status -or -not $sig.SignerCertificate -or $sig.SignerCertificate.Subject -notlike "*$($runtime.authenticode_signer_subject_contains)*") { return [pscustomobject]@{ Ok=$false; Reason='signature' } }
    return [pscustomobject]@{ Ok=$true; Reason='ok' }
}
function Start-App([string]$Python) {
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) { throw "Application entry point missing: $scriptPath" }
    & $Python -u $scriptPath | Out-Host
    return $LASTEXITCODE
}

$found = Find-CompatiblePython
if ($found) { $exitCode = Start-App $found.Executable; exit $exitCode }

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$copy = $null
$copyPath = Join-Path $Root 'launcher\copy.json'
if (Test-Path -LiteralPath $copyPath -PathType Leaf) { try { $copy = Get-Content -LiteralPath $copyPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $copy = $null } }
function BootFailure([string]$Reason) {
    return (BootText 'setup_failed' 'Python setup failed: {reason}').Replace('{reason}', $Reason)
}
function BootText([string]$Key,[string]$Fallback) {
    if ($script:copy -and $script:copy.boot) { $p = $script:copy.boot.PSObject.Properties[$Key]; if ($p -and -not [string]::IsNullOrWhiteSpace([string]$p.Value)) { return [string]$p.Value } }
    return $Fallback
}
$form = New-Object Windows.Forms.Form
$form.Text = BootText 'setup_title' 'Python Runtime Setup'
$form.Font = New-Object Drawing.Font('Microsoft YaHei UI', 9); $form.StartPosition = 'CenterScreen'; $form.FormBorderStyle = 'FixedDialog'; $form.MaximizeBox = $false; $form.MinimizeBox = $false; $form.ClientSize = New-Object Drawing.Size(640,290)
$label = New-Object Windows.Forms.Label; $label.Location = New-Object Drawing.Point(18,16); $label.Size = New-Object Drawing.Size(604,72); $label.Text = BootText 'setup_intro' "No compatible $($script:runtimeRangeLabel) runtime was found. Choose an existing Python or install the pinned x64 runtime."
$script:canDownload = $true
try { if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -ne 'X64') { $script:canDownload = $false; $label.Text += "`r`n" + (BootText 'unsupported_system' 'The automatic runtime is x64 only; on ARM64, select a compatible existing x64 Python.') } } catch { }
$form.Controls.Add($label)
$status = New-Object Windows.Forms.Label; $status.Location = New-Object Drawing.Point(18,94); $status.Size = New-Object Drawing.Size(604,88); $status.Text = ''; $form.Controls.Add($status)
$progress = New-Object Windows.Forms.ProgressBar; $progress.Location = New-Object Drawing.Point(18,191); $progress.Size = New-Object Drawing.Size(604,16); $progress.Visible = $false; $form.Controls.Add($progress)
$downloadButton = New-Object Windows.Forms.Button; $downloadButton.Location = New-Object Drawing.Point(18,231); $downloadButton.Size = New-Object Drawing.Size(184,34); $downloadButton.Text = BootText 'download_start' 'Download and start'; $form.Controls.Add($downloadButton)
$selectButton = New-Object Windows.Forms.Button; $selectButton.Location = New-Object Drawing.Point(208,231); $selectButton.Size = New-Object Drawing.Size(220,34); $selectButton.Text = BootText 'choose_python' 'Select existing Python'; $form.Controls.Add($selectButton)
$closeButton = New-Object Windows.Forms.Button; $closeButton.Location = New-Object Drawing.Point(434,231); $closeButton.Size = New-Object Drawing.Size(188,34); $closeButton.Text = BootText 'close' 'Close'; $form.Controls.Add($closeButton)
$script:form=$form; $script:status=$status; $script:progress=$progress; $script:downloadButton=$downloadButton; $script:selectButton=$selectButton; $script:closeButton=$closeButton; $script:copy=$copy
$downloadButton.Enabled=$script:canDownload
$script:downloadFailure=$null
$script:busy=$false; $script:installProc=$null; $script:client=$null; $script:tempDownload=$null; $script:closeAfterCancel=$false; $script:allowClose=$false; $script:downloadStarted=$null; $script:launchPython=$null
$timer = New-Object Windows.Forms.Timer; $timer.Interval = 300
$downloads = Join-Path $Root '.launcher\downloads'; $installerPath = Join-Path $downloads ([string]$runtime.installer_file); $target = Join-Path $Root '.launcher\python'
function Set-Idle([string]$Message) { $script:status.Text=$Message; $script:progress.Visible=$false; $script:progress.Style='Blocks'; $script:downloadButton.Enabled=$script:canDownload; $script:downloadButton.Text=BootText 'download_retry' 'Retry'; $script:selectButton.Enabled=$true; $script:closeButton.Enabled=$true; $script:busy=$false }
function Set-Busy([string]$Message,[bool]$Marquee=$false) { $script:busy=$true; $script:downloadButton.Enabled=$false; $script:selectButton.Enabled=$false; $script:closeButton.Enabled=$false; $script:status.Text=$Message; $script:progress.Visible=$true; if ($Marquee) { $script:progress.Style='Marquee' } else { $script:progress.Style='Blocks'; $script:progress.Value=0 } }
function Begin-Install([string]$Installer) {
    Set-Busy (BootText 'installing' 'Installing the verified Python runtime...') $true
    [IO.Directory]::CreateDirectory($target) | Out-Null
    $args = @('/quiet','InstallAllUsers=0',"TargetDir=$target",'Include_pip=1','Include_tcltk=1','Include_launcher=0','InstallLauncherAllUsers=0','PrependPath=0','Shortcuts=0','AssociateFiles=0','Include_test=0','Include_doc=0','Include_dev=0','Include_symbols=0','Include_debug=0')
    $psi = New-Object Diagnostics.ProcessStartInfo; $psi.FileName=$Installer; $psi.Arguments=Join-WinArgs $args; $psi.WorkingDirectory=$Root; $psi.UseShellExecute=$false; $psi.CreateNoWindow=$true; $psi.WindowStyle=[Diagnostics.ProcessWindowStyle]::Hidden
    $script:installProc = New-Object Diagnostics.Process; $script:installProc.StartInfo=$psi
    if (-not $script:installProc.Start()) { throw 'Installer could not be started.' }
    $timer.Start()
}
function Finish-Download([bool]$Success,[string]$Failure) {
    if ($script:tempDownload -and (Test-Path -LiteralPath $script:tempDownload)) { Remove-Item -LiteralPath $script:tempDownload -Force -ErrorAction SilentlyContinue }
    $script:tempDownload=$null; if ($script:client) { $script:client.Dispose() }; $script:client=$null
    if ($script:closeAfterCancel) { $script:allowClose=$true; $form.Close(); return }
    Set-Idle $Failure
}
function Start-DownloadJob {
    if (-not $script:canDownload) { Set-Idle (BootText 'unsupported_system' 'Automatic setup requires Windows x64.'); return }
    $script:downloadFailure=$null
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) { Set-Idle "Application entry point missing: $scriptPath"; return }
    [IO.Directory]::CreateDirectory($downloads) | Out-Null
    $cached = Test-Installer $installerPath
    if ($cached.Ok) { try { Begin-Install $installerPath } catch { Set-Idle (BootFailure $_.Exception.Message) }; return }
    Set-Busy ((BootText 'downloading' 'Downloading Python ({percent}%)...').Replace('{percent}','0'))
    $script:tempDownload = Join-Path $downloads ('.python-download-' + [guid]::NewGuid().ToString('N') + '.part')
    $script:downloadStarted = Get-Date
    $script:client = New-Object Net.WebClient
    $script:client.add_DownloadProgressChanged({ param($sender,$e) if (-not $script:form.IsDisposed) { $script:progress.Value=$e.ProgressPercentage; $script:status.Text=(BootText 'downloading' 'Downloading Python ({percent}%)...').Replace('{percent}', [string]$e.ProgressPercentage) } })
    $script:client.add_DownloadFileCompleted({ param($sender,$e)
        if ($script:closeAfterCancel -or $e.Cancelled) {
            $cancelText = BootText 'download_cancelled' 'Download cancelled.'
            if ($script:downloadFailure) { $cancelText = BootFailure $script:downloadFailure }
            Finish-Download $false $cancelText; return
        }
        if ($e.Error) { Finish-Download $false (BootFailure $e.Error.Message) ; return }
        $script:status.Text=BootText 'verifying' 'Verifying SHA-256 and Python Software Foundation signature...'
        $check = Test-Installer $script:tempDownload
        if (-not $check.Ok) {
            if ($check.Reason -eq 'checksum') { $msg=BootFailure 'SHA-256 mismatch: downloaded file discarded' }
            else { $msg=BootFailure 'Invalid Python Software Foundation digital signature' }
            Finish-Download $false $msg; return
        }
        try {
            if (Test-Path -LiteralPath $installerPath -PathType Leaf) { [IO.File]::Replace($script:tempDownload,$installerPath,$null) } else { [IO.File]::Move($script:tempDownload,$installerPath) }
            $script:tempDownload=$null; $script:client.Dispose(); $script:client=$null
            Begin-Install $installerPath
        } catch { Finish-Download $false (BootFailure $_.Exception.Message) }
    })
    $script:client.DownloadFileAsync([Uri]$runtime.installer_url,$script:tempDownload)
    $timer.Start()
}
$downloadButton.Add_Click({ try { Start-DownloadJob } catch { if ($script:client) { Finish-Download $false (BootFailure $_.Exception.Message) } else { Set-Idle (BootFailure $_.Exception.Message) } } })
$selectButton.Add_Click({
    $dialog = New-Object Windows.Forms.OpenFileDialog; $dialog.Title=BootText 'choose_python' 'Select python.exe'; $dialog.Filter='Python executable (python.exe)|python.exe|Executable files (*.exe)|*.exe'; $dialog.CheckFileExists=$true
    if ($dialog.ShowDialog($form) -eq [Windows.Forms.DialogResult]::OK) {
        Set-Busy (BootText 'verifying' 'Checking Python version and required standard-library modules...') $true
        $r=Invoke-PythonProbe -Launcher $dialog.FileName
        if ($r) { $script:launchPython=$r.Executable; $script:allowClose=$true; $form.Close() }
        else { Set-Idle "所选程序需要 $($script:runtimeRangeLabel)，并包含标准库模块：$($script:stdlibImportLabel)。请重新选择 python.exe。" }
    }
})
$closeButton.Add_Click({ $form.Close() })
$timer.Add_Tick({
    if ($script:client -and $script:busy -and ((Get-Date)-$script:downloadStarted).TotalSeconds -gt 600) { $script:downloadFailure='Download timeout (600 seconds)'; $script:status.Text=BootFailure $script:downloadFailure; try { $script:client.CancelAsync() } catch {} }
    if ($script:installProc -and $script:installProc.HasExited) {
        $timer.Stop(); $code=$script:installProc.ExitCode; $script:installProc.Dispose(); $script:installProc=$null
        if ($code -eq 0 -or $code -eq 3010) {
            $installed=Invoke-PythonProbe -Launcher (Join-Path $target 'python.exe')
            if ($installed) { $script:launchPython=$installed.Executable; $script:allowClose=$true; $form.Close() }
            else { Set-Idle "已安装的 Python 不符合 $($script:runtimeRangeLabel)，或缺少标准库模块：$($script:stdlibImportLabel)。请重试或选择已有 Python。" }
        } else { Set-Idle (BootFailure "Python installer exit code: $code") }
    }
})
$form.Add_FormClosing({ param($sender,$e)
    if ($script:allowClose) { return }
    if ($script:client) { $e.Cancel=$true; $script:closeAfterCancel=$true; try { $script:client.CancelAsync() } catch {}; return }
    if ($script:installProc) { $e.Cancel=$true; $script:status.Text=BootText 'installing' 'Installing Python...' }
})
[void]$form.ShowDialog(); $timer.Stop(); $timer.Dispose()
if ($script:launchPython) {
    $exitCode = Start-App $script:launchPython
    exit $exitCode
}
