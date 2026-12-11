# Fishmarket on Windows x64

Download the Windows ZIP and its matching checksum from the
[Fishmarket release](https://github.com/the-boring-crocodile/boring-services/releases/tag/fishmarket-v0.2.1).
Run `Get-FileHash .\boring-fishmarket-0.2.1-windows-x86_64.zip -Algorithm SHA256`
and compare the complete digest before extracting.

Use CPython 3.14 x64. From the extracted directory in PowerShell, create a
virtual environment and install the hash-locked wheels.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --only-binary=:all: --require-hashes --find-links wheels -r wheels/requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Fishmarket installation failed' }
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\boring-fishmarket.exe --help
```

The [Fishmarket guide](fishmarket/README.md) explains configuration, private
state and the transfer helper. The [configuration guide](docs/CONFIGURATION.md)
and [examples](examples/) are included.
