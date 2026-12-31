#Requires -Version 5.1
<#
.SYNOPSIS
Records every process start and stop on this Windows box for one minute, with CPU cost and parent, then prints who spent it.

.DESCRIPTION
Run from an elevated prompt:
  powershell -NoProfile -ExecutionPolicy Bypass -File coordinator\bin\process-cpu-trace.ps1

Event tracing only, nothing installed. A short self-check runs first and stops the run if this box does not report
what the measurement needs. The raw capture holds full command lines and stays under -OutRoot, outside any repo.
Only the files in its "send-back" folder are meant to leave the box.

.PARAMETER Seconds
Length of the recording. Default 60.
.PARAMETER OutRoot
Where captures go. Default %LOCALAPPDATA%\process-cpu-trace.
.PARAMETER Python
Python interpreter for the report. Default: python.exe on PATH, then py.exe.
#>
[CmdletBinding()]
param(
    [ValidateRange(5, 600)][int]$Seconds = 60,
    [string]$OutRoot = (Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'process-cpu-trace'),
    [string]$Python = ''
)
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$source = @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class ProcessCpuTrace
{
    [StructLayout(LayoutKind.Sequential)]
    public struct TraceProperties
    {
        public uint WnodeBufferSize, ProviderId; public ulong HistoricalContext; public long TimeStamp;
        public Guid WnodeGuid; public uint ClientContext, WnodeFlags;
        public uint BufferSize, MinimumBuffers, MaximumBuffers, MaximumFileSize, LogFileMode, FlushTimer, EnableFlags;
        public int AgeLimit; public uint NumberOfBuffers, FreeBuffers, EventsLost, BuffersWritten, LogBuffersLost, RealTimeBuffersLost;
        public IntPtr LoggerThreadId; public uint LogFileNameOffset, LoggerNameOffset;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct PropertyDescriptor { public IntPtr PropertyName; public uint ArrayIndex, Reserved; }

    delegate void EventCallback(IntPtr record);
    delegate bool ConsoleHandler(uint type);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern uint StartTraceW(out ulong session, string name, IntPtr properties);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern uint ControlTraceW(ulong session, string name, IntPtr properties, uint code);
    [DllImport("advapi32.dll", ExactSpelling = true)]
    static extern uint EnableTraceEx2(ulong session, ref Guid provider, uint code, byte level, ulong any, ulong all, uint timeout, IntPtr parameters);
    [DllImport("advapi32.dll", ExactSpelling = true, SetLastError = true)]
    static extern ulong OpenTraceW(IntPtr logfile);
    [DllImport("advapi32.dll", ExactSpelling = true)]
    static extern uint ProcessTrace(ulong[] handles, uint count, IntPtr start, IntPtr end);
    [DllImport("advapi32.dll", ExactSpelling = true)]
    static extern uint CloseTrace(ulong handle);
    [DllImport("tdh.dll", ExactSpelling = true)]
    static extern uint TdhGetPropertySize(IntPtr record, uint contexts, IntPtr context, uint count, ref PropertyDescriptor what, out uint size);
    [DllImport("tdh.dll", ExactSpelling = true)]
    static extern uint TdhGetProperty(IntPtr record, uint contexts, IntPtr context, uint count, ref PropertyDescriptor what, uint size, byte[] buffer);
    [DllImport("ntdll.dll", ExactSpelling = true)]
    static extern uint NtQuerySystemInformation(int kind, IntPtr buffer, int size, out int needed);
    [DllImport("ntdll.dll", ExactSpelling = true)]
    static extern uint NtQueryInformationProcess(IntPtr process, int kind, IntPtr buffer, int size, out int needed);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern bool QueryProcessCycleTime(IntPtr process, out ulong cycles);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern bool GetSystemTimes(out long idle, out long kernel, out long user);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern void GetSystemTimePreciseAsFileTime(out long now);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern bool SetConsoleCtrlHandler(ConsoleHandler handler, bool add);

    static readonly Guid KernelProcess = new Guid("22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716");
    static readonly Guid ClassicProcess = new Guid("3d6fa8d0-fe05-11d0-9dda-00c04fd7ba7c");
    static readonly List<string> active = new List<string>();
    static readonly ConsoleHandler onClose = delegate(uint type) { if (type >= 2) StopAll(); return false; };
    static EventCallback onEvent;
    static Exception eventError;
    static StreamWriter output;
    static Dictionary<string, long> previousCpu;
    static HashSet<string> seen;
    static int bufferSize = 1 << 20;

    public static void Open(string path)
    {
        output = new StreamWriter(path, false, new UTF8Encoding(false));
        previousCpu = null; seen = new HashSet<string>();
    }
    public static void Write(string line) { output.Write(line); output.Write('\n'); }
    public static void Close() { if (output != null) { output.Dispose(); output = null; } }
    public static long Now() { long now; GetSystemTimePreciseAsFileTime(out now); return now; }

    static IntPtr NewProperties(string file)
    {
        int head = Marshal.SizeOf(typeof(TraceProperties)), total = head + 4096;
        IntPtr p = Marshal.AllocHGlobal(total);
        Marshal.Copy(new byte[total], 0, p, total);
        TraceProperties t = new TraceProperties();
        t.WnodeBufferSize = (uint)total; t.WnodeFlags = 0x20000; t.ClientContext = 1; t.WnodeGuid = Guid.NewGuid();
        t.LogFileNameOffset = (uint)head; t.LoggerNameOffset = (uint)head + 2048;
        if (file != null)
        {
            if (file.Length > 1000) throw new ArgumentException("the trace file path is too long");
            t.BufferSize = 128; t.MinimumBuffers = 96; t.MaximumBuffers = 256; t.MaximumFileSize = 512; t.FlushTimer = 1;
            Marshal.Copy(file.ToCharArray(), 0, new IntPtr(p.ToInt64() + head), file.Length);
        }
        Marshal.StructureToPtr(t, p, false);
        return p;
    }

    // external-constraint: system logger mode gives the session its own kernel logger slot (Windows 8 on, 8 slots),
    // so the shared "NT Kernel Logger" session is never opened, changed or stopped.
    public static uint Start(string name, string file, bool kernel)
    {
        Stop(name);
        ulong session = 0; uint rc;
        IntPtr p = NewProperties(file);
        try
        {
            TraceProperties t = (TraceProperties)Marshal.PtrToStructure(p, typeof(TraceProperties));
            t.LogFileMode = 1u | (kernel ? 0x02000000u : 0x08000000u);
            t.EnableFlags = kernel ? 1u : 0u;
            Marshal.StructureToPtr(t, p, false);
            rc = StartTraceW(out session, name, p);
        }
        finally { Marshal.FreeHGlobal(p); }
        if (rc != 0) return rc;
        lock (active) { active.Add(name); }
        SetConsoleCtrlHandler(onClose, true);
        if (kernel) return 0;
        Guid provider = KernelProcess;
        rc = EnableTraceEx2(session, ref provider, 1, 5, 0x10, 0, 0, IntPtr.Zero);
        if (rc == 0) EnableTraceEx2(session, ref provider, 2, 5, 0x10, 0, 0, IntPtr.Zero);
        Thread.Sleep(300);
        return rc;
    }

    public static long[] Stop(string name)
    {
        IntPtr p = NewProperties(null);
        try
        {
            uint rc = ControlTraceW(0, name, p, 1);
            TraceProperties t = (TraceProperties)Marshal.PtrToStructure(p, typeof(TraceProperties));
            lock (active) { active.Remove(name); }
            return new long[] { rc, t.EventsLost, t.LogBuffersLost };
        }
        finally { Marshal.FreeHGlobal(p); }
    }
    public static void StopAll()
    {
        string[] names;
        lock (active) { names = active.ToArray(); }
        foreach (string name in names) Stop(name);
    }

    static byte[] Property(IntPtr record, string name)
    {
        PropertyDescriptor d = new PropertyDescriptor();
        d.PropertyName = Marshal.StringToHGlobalUni(name); d.ArrayIndex = 0xFFFFFFFF;
        try
        {
            uint size;
            if (TdhGetPropertySize(record, 0, IntPtr.Zero, 1, ref d, out size) != 0) return null;
            byte[] value = new byte[size];
            return TdhGetProperty(record, 0, IntPtr.Zero, 1, ref d, size, value) == 0 ? value : null;
        }
        finally { Marshal.FreeHGlobal(d.PropertyName); }
    }
    static string Number(byte[] v)
    {
        if (v == null || (v.Length != 4 && v.Length != 8)) return "null";
        return v.Length == 8 ? BitConverter.ToUInt64(v, 0).ToString() : BitConverter.ToUInt32(v, 0).ToString();
    }
    static string Text(byte[] v, bool wide)
    {
        if (v == null) return "null";
        string s = wide ? Encoding.Unicode.GetString(v) : Encoding.Default.GetString(v);
        int end = s.IndexOf('\0');
        return Quote(end >= 0 ? s.Substring(0, end) : s);
    }
    public static string Quote(string s)
    {
        if (s == null) return "null";
        StringBuilder b = new StringBuilder("\"");
        foreach (char c in s)
        {
            if (c == '"' || c == '\\') b.Append('\\').Append(c);
            else if (c < ' ' || c > '~') b.Append("\\u").Append(((int)c).ToString("x4"));
            else b.Append(c);
        }
        return b.Append('"').ToString();
    }

    static void OnEvent(IntPtr r)
    {
        try
        {
            byte[] guid = new byte[16];
            Marshal.Copy(new IntPtr(r.ToInt64() + 24), guid, 0, 16);
            Guid provider = new Guid(guid);
            long time = Marshal.ReadInt64(r, 16);
            int id = (ushort)Marshal.ReadInt16(r, 40), opcode = Marshal.ReadByte(r, 45);
            if (provider == ClassicProcess && (opcode == 1 || opcode == 3))
                Write("{\"t\":\"cmd\",\"time\":" + time + ",\"op\":" + opcode + ",\"pid\":" + Number(Property(r, "ProcessId"))
                    + ",\"cmd\":" + Text(Property(r, "CommandLine"), true) + "}");
            else if (provider == KernelProcess && (id == 1 || id == 2 || id == 15))
            {
                string line = "{\"t\":\"" + (id == 1 ? "start" : id == 2 ? "stop" : "rundown") + "\",\"time\":" + time
                    + ",\"pid\":" + Number(Property(r, "ProcessID")) + ",\"seq\":" + Number(Property(r, "ProcessSequenceNumber"))
                    + ",\"create\":" + Number(Property(r, "CreateTime"));
                if (id == 2) line += ",\"exit\":" + Number(Property(r, "ExitTime")) + ",\"cycles\":" + Number(Property(r, "CPUCycleCount"));
                else line += ",\"ppid\":" + Number(Property(r, "ParentProcessID")) + ",\"pseq\":" + Number(Property(r, "ParentProcessSequenceNumber"));
                Write(line + ",\"image\":" + Text(Property(r, "ImageName"), id != 2) + "}");
            }
        }
        catch (Exception e) { if (eventError == null) eventError = e; }
    }

    // external-constraint: offsets are EVENT_TRACE_LOGFILEW on 64-bit Windows (448 bytes); the script refuses 32-bit.
    public static uint Decode(string file)
    {
        eventError = null; onEvent = OnEvent;
        IntPtr name = Marshal.StringToHGlobalUni(file), log = Marshal.AllocHGlobal(448);
        try
        {
            Marshal.Copy(new byte[448], 0, log, 448);
            Marshal.WriteIntPtr(log, 0, name);
            Marshal.WriteInt32(log, 28, 0x10000000);
            Marshal.WriteIntPtr(log, 424, Marshal.GetFunctionPointerForDelegate(onEvent));
            ulong handle = OpenTraceW(log);
            if (handle == ulong.MaxValue) return (uint)Marshal.GetLastWin32Error();
            uint rc = ProcessTrace(new ulong[] { handle }, 1, IntPtr.Zero, IntPtr.Zero);
            CloseTrace(handle);
            if (eventError != null) throw eventError;
            return rc;
        }
        finally { Marshal.FreeHGlobal(log); Marshal.FreeHGlobal(name); }
    }

    static IntPtr SystemInformation(int kind, int size, out int length)
    {
        while (true)
        {
            IntPtr p = Marshal.AllocHGlobal(size);
            uint status = NtQuerySystemInformation(kind, p, size, out length);
            if (status == 0) return p;
            Marshal.FreeHGlobal(p);
            if (status != 0xC0000004) throw new InvalidOperationException("NtQuerySystemInformation " + kind + " failed: 0x" + status.ToString("x"));
            size = Math.Max(size, length) + 65536;
            if (kind == 5) bufferSize = size;
        }
    }
    static string CommandLine(IntPtr process)
    {
        int needed;
        NtQueryInformationProcess(process, 60, IntPtr.Zero, 0, out needed);
        if (needed < 16 || needed > 1 << 20) return null;
        IntPtr p = Marshal.AllocHGlobal(needed);
        try
        {
            if (NtQueryInformationProcess(process, 60, p, needed, out needed) != 0) return null;
            IntPtr text = Marshal.ReadIntPtr(p, 8);
            return text == IntPtr.Zero ? "" : Marshal.PtrToStringUni(text, (ushort)Marshal.ReadInt16(p, 0) / 2);
        }
        finally { Marshal.FreeHGlobal(p); }
    }

    // trap: PowerShell hands $null to a string parameter as "".
    public static void Tick(string detail)
    {
        long now = Now(), idle, kernel, user, dpc = 0, interrupt = 0, living = 0;
        int length, count = 0, cpus;
        if (!GetSystemTimes(out idle, out kernel, out user)) throw new InvalidOperationException("GetSystemTimes failed");
        IntPtr c = SystemInformation(8, 48 * Environment.ProcessorCount, out length);
        cpus = length / 48;
        for (int i = 0; i < cpus; i++) { dpc += Marshal.ReadInt64(c, i * 48 + 24); interrupt += Marshal.ReadInt64(c, i * 48 + 32); }
        Marshal.FreeHGlobal(c);
        Dictionary<string, long> cpuNow = new Dictionary<string, long>();
        IntPtr list = SystemInformation(5, bufferSize, out length);
        try
        {
            for (long at = list.ToInt64(); ; )
            {
                IntPtr e = new IntPtr(at);
                long pid = Marshal.ReadInt64(e, 80);
                if (pid != 0)
                {
                    long created = Marshal.ReadInt64(e, 32), cpu = Marshal.ReadInt64(e, 40) + Marshal.ReadInt64(e, 48), before = 0;
                    string key = pid + ":" + created;
                    cpuNow[key] = cpu; count++;
                    if (previousCpu != null) { previousCpu.TryGetValue(key, out before); living += cpu - before; }
                    if (!string.IsNullOrEmpty(detail)) WriteProcess(detail, e, pid, created, cpu);
                }
                int next = Marshal.ReadInt32(e, 0);
                if (next == 0) break;
                at += next;
            }
        }
        finally { Marshal.FreeHGlobal(list); }
        previousCpu = cpuNow;
        Write("{\"t\":\"tick\",\"time\":" + now + ",\"cpus\":" + cpus + ",\"idle\":" + idle + ",\"kernel\":" + kernel + ",\"user\":" + user
            + ",\"dpc\":" + dpc + ",\"interrupt\":" + interrupt + ",\"living\":" + living + ",\"processes\":" + count + "}");
    }
    static void WriteProcess(string detail, IntPtr e, long pid, long created, long cpu)
    {
        IntPtr name = Marshal.ReadIntPtr(e, 64);
        string image = name == IntPtr.Zero ? null : Marshal.PtrToStringUni(name, (ushort)Marshal.ReadInt16(e, 56) / 2), command = null, cycles = "null";
        IntPtr process = OpenProcess(0x1000, false, (uint)pid);
        if (process != IntPtr.Zero)
        {
            ulong n;
            if (QueryProcessCycleTime(process, out n)) cycles = n.ToString();
            command = CommandLine(process);
            CloseHandle(process);
        }
        Write("{\"t\":\"proc\",\"at\":\"" + detail + "\",\"pid\":" + pid + ",\"ppid\":" + Marshal.ReadInt64(e, 88) + ",\"create\":" + created
            + ",\"cpu\":" + cpu + ",\"cycles\":" + cycles + ",\"image\":" + Quote(image) + ",\"cmd\":" + Quote(command) + "}");
    }

    // Stand-in for the kernel logger: read each new process's command line while it lives.
    public static void Poll(int milliseconds)
    {
        long until = Now() + milliseconds * 10000L;
        while (Now() < until)
        {
            int length;
            IntPtr list = SystemInformation(5, bufferSize, out length);
            try
            {
                for (long at = list.ToInt64(); ; )
                {
                    IntPtr e = new IntPtr(at);
                    long pid = Marshal.ReadInt64(e, 80), created = Marshal.ReadInt64(e, 32);
                    if (pid != 0 && seen.Add(pid + ":" + created))
                    {
                        IntPtr process = OpenProcess(0x1000, false, (uint)pid);
                        if (process != IntPtr.Zero)
                        {
                            Write("{\"t\":\"cmd\",\"time\":" + created + ",\"op\":0,\"pid\":" + pid + ",\"cmd\":" + Quote(CommandLine(process)) + "}");
                            CloseHandle(process);
                        }
                    }
                    int next = Marshal.ReadInt32(e, 0);
                    if (next == 0) break;
                    at += next;
                }
            }
            finally { Marshal.FreeHGlobal(list); }
            Thread.Sleep(20);
        }
    }
}
'@

$costSession = 'process-cpu-trace-cost'
$commandSession = 'process-cpu-trace-commands'

function Stop-WithMessage([string]$Message) {
    Write-Host ''
    Write-Host "STOPPED: $Message" -ForegroundColor Red
    exit 2
}

function Invoke-Capture([string]$Folder, [int]$Length, [bool]$UseKernelLogger, [scriptblock]$During) {
    $costFile = Join-Path $Folder 'cost.etl'
    $commandFile = Join-Path $Folder 'commands.etl'
    $lost = @{}
    [ProcessCpuTrace]::Open((Join-Path $Folder 'capture.jsonl'))
    try {
        $rc = [ProcessCpuTrace]::Start($costSession, $costFile, $false)
        if ($rc -ne 0) { throw "Windows refused the process trace (error $rc)." }
        if ($UseKernelLogger) {
            $rc = [ProcessCpuTrace]::Start($commandSession, $commandFile, $true)
            if ($rc -ne 0) {
                Write-Host "Windows would not give this script its own kernel logger (error $rc). Nobody else's was touched."
                Write-Host 'Command lines will be read from the running processes instead; very short ones may be missed.'
                $UseKernelLogger = $false
            }
        }
        [ProcessCpuTrace]::Tick('start')
        $clock = [Diagnostics.Stopwatch]::StartNew()
        if ($During) { & $During }
        for ($second = 1; $second -le $Length; $second++) {
            $wait = [int]($second * 1000 - $clock.ElapsedMilliseconds)
            if ($wait -gt 0) {
                if ($UseKernelLogger) { Start-Sleep -Milliseconds $wait } else { [ProcessCpuTrace]::Poll($wait) }
            }
            if ($second -eq $Length) { [ProcessCpuTrace]::Tick('end') } else { [ProcessCpuTrace]::Tick($null) }
        }
        $names = @($costSession)
        if ($UseKernelLogger) { $names += $commandSession }
        foreach ($name in $names) {
            $result = [ProcessCpuTrace]::Stop($name)
            if ($result[0] -ne 0) { throw "Could not stop the trace session $name (error $($result[0]))." }
            $lost[$name] = @{ events_lost = $result[1]; buffers_lost = $result[2] }
        }
        $rc = [ProcessCpuTrace]::Decode($costFile)
        if ($rc -ne 0) { throw "Could not read the process trace back (error $rc)." }
        if ($UseKernelLogger) {
            $rc = [ProcessCpuTrace]::Decode($commandFile)
            if ($rc -ne 0) { throw "Could not read the command-line trace back (error $rc)." }
        }
        $meta = [ordered]@{
            t = 'meta'; format = 1; seconds = $Length; trace_pid = $PID; user = $env:USERNAME
            commands = $(if ($UseKernelLogger) { 'kernel logger' } else { 'polling' }); sessions = $lost
            windows = [Environment]::OSVersion.Version.ToString()
        }
        [ProcessCpuTrace]::Write((ConvertTo-Json $meta -Compress -Depth 5))
    } finally {
        [ProcessCpuTrace]::StopAll()
        [ProcessCpuTrace]::Close()
    }
    return $UseKernelLogger
}

function Start-Known([string]$Arguments) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path ([Environment]::SystemDirectory) 'cmd.exe'
    $info.Arguments = $Arguments
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    return [Diagnostics.Process]::Start($info)
}

function Test-Box([string]$Folder) {
    $known = @{}
    $kernel = Invoke-Capture $Folder 3 $true {
        $known.outer = Start-Known '/d /c "cmd /d /c rem process-cpu-trace-inner"'
        $known.busy = Start-Known '/d /c "for /L %i in (1,1,100000) do @rem process-cpu-trace-busy"'
        foreach ($p in $known.Values) { if (-not $p.WaitForExit(20000)) { $p.Kill() } }
    }
    $wanted = '"p?pid":(' + $known.outer.Id + '|' + $known.busy.Id + '),'
    $lines = @([IO.File]::ReadAllLines((Join-Path $Folder 'capture.jsonl')) | Where-Object { $_ -match $wanted } | ForEach-Object { ConvertFrom-Json $_ })
    $starts = @($lines | Where-Object { $_.t -eq 'start' })
    $stops = @($lines | Where-Object { $_.t -eq 'stop' })
    $cost = @{}
    foreach ($p in $known.Values) {
        $start = @($starts | Where-Object { $_.pid -eq $p.Id -and $_.ppid -eq $PID -and $_.image -like '*cmd.exe' })
        if ($start.Count -ne 1) { return 'the trace did not show a process this script started, or named the wrong parent for it.' }
        if ($null -eq $start[0].pseq -or $null -eq $start[0].seq) { return 'this Windows does not put sequence numbers in the start event (ProcessSequenceNumber).' }
        $stop = @($stops | Where-Object { $_.pid -eq $p.Id -and $_.seq -eq $start[0].seq })
        if ($stop.Count -ne 1) { return 'the trace did not show the end of a process this script started.' }
        if ($null -eq $stop[0].cycles) { return 'this Windows does not put the CPU cost in the stop event (CPUCycleCount).' }
        if ($stop[0].cycles -le 0) { return 'the stop event has CPUCycleCount, but it is zero for a process that did work.' }
        $cost[$p.Id] = $stop[0].cycles
    }
    if (-not @($starts | Where-Object { $_.ppid -eq $known.outer.Id -and $_.image -like '*cmd.exe' }).Count) {
        return 'the trace did not link a grandchild process to its parent.'
    }
    if ($cost[$known.busy.Id] -le $cost[$known.outer.Id]) { return 'a busy process did not cost more than an idle one in the trace.' }
    $script:commandsWork = $kernel -and @($lines | Where-Object { $_.t -eq 'cmd' -and $_.pid -eq $known.busy.Id -and $_.cmd -like '*process-cpu-trace-busy*' }).Count -gt 0
    if ($kernel -and -not $script:commandsWork) {
        Write-Host 'The kernel logger ran but gave no command lines. They will be read from the running processes instead.'
    }
    return $null
}

function Find-Python {
    if ($Python) { return @($Python) }
    $found = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike '*\WindowsApps\*' } | Select-Object -First 1
    if ($found) { return @($found.Source) }
    $found = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { return @($found.Source, '-3') }
    return @()
}

if ($env:OS -ne 'Windows_NT') { Stop-WithMessage 'this measures a Windows box and only runs on one.' }
if ([IntPtr]::Size -ne 8) { Stop-WithMessage 'use the normal 64-bit PowerShell, not the (x86) one.' }
$identity = New-Object Security.Principal.WindowsPrincipal ([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Stop-WithMessage 'this needs an elevated prompt. Right-click PowerShell or Terminal, choose "Run as administrator", and run the same command again.'
}
for ($up = [IO.DirectoryInfo][IO.Path]::GetFullPath($OutRoot); $up; $up = $up.Parent) {
    if (Test-Path -LiteralPath (Join-Path $up.FullName '.git')) { Stop-WithMessage 'the raw capture holds full command lines, so -OutRoot must be outside any git repo.' }
}

$interpreter = @(Find-Python)
if (-not $interpreter.Count) { Stop-WithMessage 'no Python was found to write the report. Run the same command again with -Python <path to python.exe>.' }

$folder = Join-Path $OutRoot (Get-Date -Format 'yyyyMMdd-HHmmss')
$checkFolder = Join-Path $folder 'self-check'
$rawFolder = Join-Path $folder 'raw-keep-private'
$sendFolder = Join-Path $folder 'send-back'
foreach ($d in $checkFolder, $rawFolder, $sendFolder) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
$capture = Join-Path $rawFolder 'capture.jsonl'
$mutex = $null
$commandsWork = $false
try {
    Add-Type -TypeDefinition $source -Language CSharp -IgnoreWarnings
    $mutex = New-Object Threading.Mutex $false, 'Global\process-cpu-trace'
    if (-not $mutex.WaitOne(0)) { $mutex.Dispose(); $mutex = $null; Stop-WithMessage 'another copy of this script is recording right now.' }
    [Diagnostics.Process]::GetCurrentProcess().PriorityClass = 'High'

    Write-Host 'Checking that this box reports what is needed (about 5 seconds)...'
    $problem = Test-Box $checkFolder
    if ($problem) { Stop-WithMessage "self-check failed: $problem Nothing was recorded. Send this message back. The check's files are in $checkFolder (private)." }
    Remove-Item -LiteralPath $checkFolder -Recurse -Force
    Write-Host "Self-check passed. Recording for $Seconds seconds. Keep working as you normally do."
    Write-Host 'Meanwhile, look at Task Manager > Processes and remember the CPU % beside "Transient processes".'
    Invoke-Capture $rawFolder $Seconds $commandsWork $null | Out-Null
    Write-Host 'Recording finished.'
} catch {
    Stop-WithMessage "$($_.Exception.Message) No trace session was left running."
} finally {
    if ('ProcessCpuTrace' -as [type]) { [ProcessCpuTrace]::StopAll() }
    if ($mutex) { $mutex.ReleaseMutex(); $mutex.Dispose() }
}

$reading = ''
try { $reading = Read-Host 'CPU % you saw beside "Transient processes" (just press Enter if you did not look)' } catch { $reading = '' }
$arguments = @((Join-Path $PSScriptRoot 'process-cpu-trace-report.py'), '--capture', $capture, '--out', $sendFolder)
if ($reading -match '^\s*(\d+([.,]\d+)?)\s*%?\s*$') { $arguments += @('--task-manager-percent', ($Matches[1] -replace ',', '.')) }
$arguments = @($interpreter | Select-Object -Skip 1) + $arguments
& $interpreter[0] @arguments
$code = $LASTEXITCODE
Write-Host ''
if ($code -gt 1) { Stop-WithMessage "the report failed. The recording is saved in $capture (private)." }
Write-Host "Send back this file: $(Join-Path $sendFolder 'process-cpu-trace.json')"
Write-Host "Do not send $rawFolder : it holds full command lines. Delete it when you are done."
exit $code
