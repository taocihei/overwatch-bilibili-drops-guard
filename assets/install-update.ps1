param(
    [string]$Target, [string]$Package, [string]$Digest,
    [string]$FromVersion, [string]$ToVersion, [int]$OwnerId, [string]$ErrorFile,
    [ValidateRange(1, 90)][int]$StartupTimeoutSeconds = 90
)
$ErrorActionPreference = 'Stop'
$stage = $PSScriptRoot
$next = Join-Path $stage 'candidate.exe'
$backup = Join-Path $stage 'previous.exe'
$displaced = Join-Path $stage 'displaced.exe'
$ready = Join-Path $stage 'ready'
$proceed = Join-Path $stage 'install'
$cancel = Join-Path $stage 'cancel'
$approved = $false
$locked = $false
$mutex = $null
$owner = $null
$app = $null
$startupEvent = $null
$originalDigest = $null
$backupDigest = $null
$env:OVERWATCH_UPDATE_READY = $null
$env:PYINSTALLER_RESET_ENVIRONMENT = '1'

function Initialize-UpdateProcess {
    # Assign the suspended process before it can start the PyInstaller child.
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public sealed class UpdateProcess : IDisposable
{
    private const uint CreateSuspended = 0x4;
    private const uint WaitTimeout = 0x102;
    private const int JobBasicAccountingInformation = 1;
    private readonly IntPtr job;
    private readonly IntPtr process;

    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfo
    {
        public int Size;
        public IntPtr Reserved, Desktop, Title;
        public int X, Y, XSize, YSize, XCountChars, YCountChars, FillAttribute, Flags;
        public short ShowWindow, ReservedSize;
        public IntPtr ReservedBytes, StdInput, StdOutput, StdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        public IntPtr Process, Thread;
        public int ProcessId, ThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JobAccounting
    {
        public long UserTime, KernelTime, PeriodUserTime, PeriodKernelTime;
        public uint PageFaultCount, TotalProcesses, ActiveProcesses, TerminatedProcesses;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool CreateProcess(string application, StringBuilder command, IntPtr processAttributes,
        IntPtr threadAttributes, bool inheritHandles, uint flags, IntPtr environment, string directory,
        ref StartupInfo startup, out ProcessInfo processInfo);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool QueryInformationJobObject(IntPtr job, int kind, out JobAccounting accounting,
        int length, IntPtr returnedLength);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateJobObject(IntPtr job, uint exitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateProcess(IntPtr process, uint exitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);

    private UpdateProcess(IntPtr jobHandle, IntPtr processHandle)
    {
        job = jobHandle;
        process = processHandle;
    }

    public static UpdateProcess Start(string executable, string directory)
    {
        IntPtr job = CreateJobObject(IntPtr.Zero, null);
        if (job == IntPtr.Zero) throw new Win32Exception();
        var info = new ProcessInfo();
        var startup = new StartupInfo { Size = Marshal.SizeOf(typeof(StartupInfo)) };
        try
        {
            var command = new StringBuilder("\"" + executable + "\"");
            if (!CreateProcess(executable, command, IntPtr.Zero, IntPtr.Zero, false, CreateSuspended,
                IntPtr.Zero, directory, ref startup, out info))
                throw new Win32Exception();
            if (!AssignProcessToJobObject(job, info.Process) || ResumeThread(info.Thread) == uint.MaxValue)
                throw new Win32Exception();
            return new UpdateProcess(job, info.Process);
        }
        catch
        {
            if (info.Process != IntPtr.Zero)
            {
                TerminateProcess(info.Process, 1);
                CloseHandle(info.Process);
            }
            CloseHandle(job);
            throw;
        }
        finally
        {
            if (info.Thread != IntPtr.Zero) CloseHandle(info.Thread);
        }
    }

    public bool IsRunning()
    {
        return WaitForSingleObject(process, 0) == WaitTimeout;
    }

    private uint ActiveProcesses()
    {
        JobAccounting accounting;
        if (!QueryInformationJobObject(job, JobBasicAccountingInformation, out accounting,
            Marshal.SizeOf(typeof(JobAccounting)), IntPtr.Zero))
            throw new Win32Exception();
        return accounting.ActiveProcesses;
    }

    public void Stop()
    {
        if (ActiveProcesses() == 0) return;
        if (!TerminateJobObject(job, 1)) throw new Win32Exception();
        var timer = Stopwatch.StartNew();
        while (ActiveProcesses() != 0)
        {
            if (timer.ElapsedMilliseconds >= 10000)
                throw new TimeoutException("The updated application could not be stopped.");
            Thread.Sleep(100);
        }
    }

    public void Dispose()
    {
        CloseHandle(process);
        CloseHandle(job);
    }
}
'@
}

function Get-Digest([string]$Path) {
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try { return [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '') }
        finally { $stream.Dispose() }
    } finally { $hasher.Dispose() }
}

function Start-PreviousApplication {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $Target
    $info.WorkingDirectory = [IO.Path]::GetDirectoryName($Target)
    $info.UseShellExecute = $false
    $previous = [Diagnostics.Process]::Start($info)
    if ($previous) { $previous.Dispose() }
}

function Replace-WhenAvailable([string]$Source, [string]$Saved, [string]$ExpectedDigest) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            if ((Get-Digest $Target) -ne $ExpectedDigest) {
                throw 'The executable changed during the update. It has been left in place.'
            }
            [IO.File]::Replace($Source, $Target, $Saved)
            return
        } catch {
            $cause = $_.Exception.GetBaseException()
            if ([IO.File]::Exists($Saved) -or ![IO.File]::Exists($Target) -or
                $timer.ElapsedMilliseconds -ge 25000 -or
                ($cause -isnot [IO.IOException] -and $cause -isnot [UnauthorizedAccessException])) { throw }
            Start-Sleep -Milliseconds 250
        }
    }
}

try {
    $owner = [Diagnostics.Process]::GetProcessById($OwnerId)
    # Keep a handle to the actual owner so an exited PID cannot be reused.
    $null = $owner.Handle
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $targetKey = [BitConverter]::ToString($hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($Target.ToUpperInvariant())))
    } finally { $hasher.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\OverwatchBiliDrops.Update.$targetKey")
    try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { throw 'Another update is already running.' }

    [IO.File]::Copy($Package, $next)
    if ((Get-Digest $next) -ne $Digest -or
        [Diagnostics.FileVersionInfo]::GetVersionInfo($next).ProductVersion -ne $ToVersion -or
        [Diagnostics.FileVersionInfo]::GetVersionInfo($Target).ProductVersion -ne $FromVersion -or
        [version]$ToVersion -le [version]$FromVersion) { throw 'Release verification failed.' }
    $originalDigest = Get-Digest $Target
    Initialize-UpdateProcess
    $eventName = 'Local\OverwatchBiliDrops-Ready-' + [Guid]::NewGuid().ToString('N')
    $eventCreated = $false
    $startupEvent = [Threading.EventWaitHandle]::new($false, 'ManualReset', $eventName, [ref]$eventCreated)
    if (!$eventCreated) { throw 'Could not allocate a unique startup event.' }

    [IO.File]::WriteAllText($ready, '')
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while (![IO.File]::Exists($proceed)) {
        if ($owner.HasExited -or [IO.File]::Exists($cancel) -or $timer.ElapsedMilliseconds -ge 60000) { return }
        Start-Sleep -Milliseconds 100
    }
    if ([IO.File]::Exists($cancel)) { return }
    $approved = $true
    if (!$owner.WaitForExit(30000)) { throw 'The application is still open.' }
    if ((Get-Digest $next) -ne $Digest) { throw 'The staged update changed before installation.' }

    # The PyInstaller bootloader can hold the old executable after Tk exits.
    Replace-WhenAvailable $next $backup $originalDigest
    $backupDigest = Get-Digest $backup
    if ($backupDigest -ne $originalDigest -or (Get-Digest $Target) -ne $Digest) {
        throw 'An executable changed during replacement.'
    }

    $env:OVERWATCH_UPDATE_READY = $eventName
    try { $app = [UpdateProcess]::Start($Target, [IO.Path]::GetDirectoryName($Target)) }
    finally { $env:OVERWATCH_UPDATE_READY = $null }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while (!$startupEvent.WaitOne(150)) {
        if (!$app.IsRunning()) { throw 'The new application exited before its window was ready.' }
        if ($timer.Elapsed.TotalSeconds -ge $StartupTimeoutSeconds) {
            throw 'The new application did not show a ready window before the startup deadline.'
        }
    }
    try { [IO.File]::Delete($backup) } catch {}
    try { [IO.File]::Delete($ErrorFile) } catch {}
} catch {
    if (!$approved) {
        [IO.File]::WriteAllText((Join-Path $stage 'prepare-error.txt'), $_.Exception.Message)
        exit 1
    }

    $reason = $_.Exception.Message
    $restoredDigest = $originalDigest
    try {
        if ($app) { $app.Stop() }
        if ([IO.File]::Exists($backup)) {
            if (!$backupDigest) { $backupDigest = $originalDigest }
            if ((Get-Digest $backup) -ne $backupDigest) { throw 'The recovery executable changed.' }
            if ([IO.File]::Exists($Target)) {
                Replace-WhenAvailable $backup $displaced $Digest
                if ((Get-Digest $displaced) -ne $Digest) {
                    # Preserve a file placed at the target between rechecking and replacing.
                    Replace-WhenAvailable $displaced $backup $backupDigest
                    throw 'The executable was changed by another process during rollback.'
                }
                [IO.File]::Delete($displaced)
            } else {
                # ReplaceFile can leave the old image in its backup path on a partial failure.
                [IO.File]::Move($backup, $Target)
            }
            $restoredDigest = $backupDigest
        }
    } catch {
        $reason += " $($_.Exception.Message)"
        $restoredDigest = $null
    }
    foreach ($file in @($backup, $displaced)) {
        if ([IO.File]::Exists($file)) { $reason += " Recovery copy: $file" }
    }
    try {
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($ErrorFile)) | Out-Null
        [IO.File]::WriteAllText($ErrorFile, $reason)
    } finally {
        if ($restoredDigest -eq $originalDigest -and $owner.HasExited -and [IO.File]::Exists($Target) -and
            (Get-Digest $Target) -eq $originalDigest) { Start-PreviousApplication }
    }
    exit 1
} finally {
    if ($app) { $app.Dispose() }
    if ($startupEvent) { $startupEvent.Dispose() }
    if ($owner) { $owner.Dispose() }
    if ($locked) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
    foreach ($file in @($next, $ready, $proceed, $cancel, $PSCommandPath)) {
        try { [IO.File]::Delete($file) } catch {}
    }
    # Recovery files survive cleanup when the safe rollback cannot complete.
    try { [IO.Directory]::Delete($stage, $false) } catch {}
}
