@echo off
rem Guest setup for a freshly installed test VM: copy vm\oem to C:\OEM and run this once, elevated.
rem (The dockurr/windows image these guests were first installed with ran it at the end of setup.)
powershell -NoProfile -ExecutionPolicy Bypass -File C:\OEM\setup-ssh.ps1 > C:\OEM\setup-ssh.log 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -File C:\OEM\guest-clock.ps1 > C:\OEM\guest-clock.log 2>&1
