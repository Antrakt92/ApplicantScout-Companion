# Install the pinned toolchain used by the Windows packaging jobs.
$ErrorActionPreference = 'Stop'
if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'The pinned Inno Setup installer requires x64 Windows.'
}

$Url = 'https://github.com/jrsoftware/issrc/releases/download/is-7_1_1/innosetup-7.1.1-x64.exe'
$ExpectedSHA256 = '8A5A6711C3766A6E5FB74F280BA0E3551E719CE94538D901FDBD1F8F9920B3F0'
$Installer = Join-Path ([IO.Path]::GetTempPath()) "innosetup-7.1.1-$([guid]::NewGuid().ToString('N')).exe"

try {
    Invoke-WebRequest -Uri $Url -OutFile $Installer
    if ((Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash -ne $ExpectedSHA256) {
        throw 'Inno Setup installer SHA-256 does not match the pinned release.'
    }
    $Signature = Get-AuthenticodeSignature -LiteralPath $Installer
    if ($Signature.Status -ne 'Valid' -or
        $Signature.SignerCertificate.Subject -notmatch '(?i)(^|, )O=Pyrsys B\.V\.(,|$)') {
        throw 'Inno Setup installer must carry a valid Pyrsys B.V. signature.'
    }

    $Process = Start-Process -FilePath $Installer -ArgumentList @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER'
    ) -Wait -PassThru
    if ($Process.ExitCode -ne 0) {
        throw "Inno Setup installation failed with exit code $($Process.ExitCode)."
    }
}
finally {
    Remove-Item -LiteralPath $Installer -ErrorAction SilentlyContinue
}
