# AI Hive's helper on the user's test PC (app/remote_tests.py).
#
# AI Hive sends this text over SSH at the start of every run and it runs from
# memory, so an update never leaves an old copy in use and nothing has to be
# installed but Git. For Windows PowerShell 5.1, which every Windows 10 and
# 11 has. Plain ASCII.
#
# In, on stdin: one line of JSON (the request), then any of
#     "." newline            this PC is still there
#     "B <n>" newline <n bytes>   the bundle the `need` event asked for
# The end of stdin, or SILENCE_S without a byte, ends the run: a laptop that
# sleeps or loses the network never leaves tests running here.
#
# Out, on stdout: lines of "<nonce> {json}". The tests' own output goes to a
# log file and travels only inside JSON strings, so nothing a test prints can
# pass for a result. Without an `ended` event the tests could not run.
#
# It writes only inside one folder that holds its marker file, and never
# deletes a slot or a project: deleting a tree through a Windows junction can
# empty the folder behind it, so that is the user's to do.
param($In)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$SILENCE_S = 90
$QUEUE_S = 3600
$QUEUED_EVERY_S = 10
$MIN_FREE = 1GB
$KEEP_LOGS = 20
$KEEP_COMMITS = 100
$KEEP_RESULTS = 500
$LOG_HALF = 2MB
$MARKER = '.aihive-tests'
# the end of a `git ls-tree` line, whose path comes after a tab
$DEPENDENCIES = '[\t/](requirements[^/]*\.txt|requirements/.+\.txt|pyproject\.toml|setup\.py|setup\.cfg|Pipfile|Pipfile\.lock|' +
    'uv\.lock|poetry\.lock|environment\.ya?ml|package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|' +
    'Cargo\.lock|go\.sum|Gemfile|Gemfile\.lock|composer\.json|composer\.lock|[^/]+\.(cs|fs|vb)proj|' +
    'Directory\.Packages\.props|packages\.lock\.json)$'

Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class AIHive {
  // ------------------------------------------------ what this PC hears
  static readonly Stopwatch clock = Stopwatch.StartNew();
  static readonly ManualResetEvent got = new ManualResetEvent(false);
  static Stream input;
  static long last, silence;
  static volatile bool gone;
  static string bundle;

  public static long Now { get { return clock.ElapsedMilliseconds; } }
  public static bool Alive {
    get { return !gone && Now - Interlocked.Read(ref last) < silence; }
  }

  public static string ReadLine(Stream s) {
    var line = new MemoryStream();
    while (true) {
      int b = s.ReadByte();
      if (b < 0) return null;
      if (b == 10) return Encoding.UTF8.GetString(line.ToArray());
      line.WriteByte((byte)b);
    }
  }

  public static void Listen(Stream s, int silenceSeconds, string bundlePath) {
    input = s;
    bundle = bundlePath;
    silence = silenceSeconds * 1000L;
    Interlocked.Exchange(ref last, Now);
    var t = new Thread(Pump);
    t.IsBackground = true;
    t.Start();
  }

  static void Pump() {
    try {
      string line;
      while ((line = ReadLine(input)) != null) {
        Interlocked.Exchange(ref last, Now);
        if (line.StartsWith("B ")) Receive(long.Parse(line.Substring(2)));
      }
    } catch (Exception) { }
    gone = true;
  }

  static void Receive(long left) {
    var buffer = new byte[65536];
    using (var f = new FileStream(bundle, FileMode.Create)) {
      while (left > 0) {
        int n = input.Read(buffer, 0, (int)Math.Min(buffer.Length, left));
        if (n <= 0) throw new EndOfStreamException();
        Interlocked.Exchange(ref last, Now);
        f.Write(buffer, 0, n);
        left -= n;
      }
    }
    got.Set();
  }

  public static bool WaitBundle() {
    while (!got.WaitOne(200)) if (!Alive) return false;
    return true;
  }

  // ------------------------------------------------ one command, whole
  // In a job of its own that dies with this process (kill on close), from
  // its first instruction (started suspended), so no grandchild is missed.
  [StructLayout(LayoutKind.Sequential)]
  struct SecurityAttributes { public int length; public IntPtr sd; public int inherit; }
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  struct StartupInfo {
    public int cb; public string reserved, desktop, title;
    public int x, y, xSize, ySize, xChars, yChars, fill, flags;
    public short show, reserved2; public IntPtr reserved3;
    public IntPtr stdIn, stdOut, stdErr;
  }
  [StructLayout(LayoutKind.Sequential)]
  struct ProcessInfo { public IntPtr process, thread; public int pid, tid; }
  [StructLayout(LayoutKind.Sequential)]
  struct BasicLimits {
    public long processTime, jobTime; public uint flags;
    public UIntPtr minSet, maxSet; public uint active; public UIntPtr affinity;
    public uint priority, scheduling;
  }
  [StructLayout(LayoutKind.Sequential)]
  struct ExtendedLimits {
    public BasicLimits basic;
    public ulong io1, io2, io3, io4, io5, io6;
    public UIntPtr processMemory, jobMemory, peakProcess, peakJob;
  }
  [StructLayout(LayoutKind.Sequential)]
  struct Accounting {
    public long a, b, c, d; public uint faults, total, active, terminated;
  }
  const string K = "kernel32.dll";
  [DllImport(K, SetLastError = true, CharSet = CharSet.Unicode)]
  static extern IntPtr CreateFile(string name, uint access, uint share, ref SecurityAttributes sa, uint create, uint flags, IntPtr template);
  [DllImport(K, SetLastError = true, CharSet = CharSet.Unicode)]
  static extern bool CreateProcess(string app, StringBuilder line, IntPtr pa, IntPtr ta, bool inherit, uint flags, IntPtr env, string cwd, ref StartupInfo si, out ProcessInfo pi);
  [DllImport(K, SetLastError = true, CharSet = CharSet.Unicode)]
  static extern IntPtr CreateJobObject(IntPtr sa, string name);
  [DllImport(K, SetLastError = true)]
  static extern bool SetInformationJobObject(IntPtr job, int kind, ref ExtendedLimits info, int size);
  [DllImport(K, SetLastError = true)]
  static extern bool QueryInformationJobObject(IntPtr job, int kind, out Accounting info, int size, IntPtr got);
  [DllImport(K, SetLastError = true)]
  static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
  [DllImport(K)] static extern bool TerminateJobObject(IntPtr job, uint code);
  [DllImport(K)] static extern bool TerminateProcess(IntPtr process, uint code);
  [DllImport(K)] static extern uint ResumeThread(IntPtr thread);
  [DllImport(K)] static extern uint WaitForSingleObject(IntPtr h, uint ms);
  [DllImport(K)] static extern bool GetExitCodeProcess(IntPtr h, out uint code);
  [DllImport(K)] static extern bool CloseHandle(IntPtr h);
  [DllImport(K)] static extern uint SetThreadExecutionState(uint flags);

  // system required, until the calling thread ends
  public static void KeepAwake() { SetThreadExecutionState(0x80000001); }

  // why the last Run was cut short: "", "time" or "gone"
  public static string Cut = "";

  static IntPtr Open(string name, uint access, uint create) {
    var sa = new SecurityAttributes();
    sa.length = Marshal.SizeOf(typeof(SecurityAttributes));
    sa.inherit = 1;
    IntPtr h = CreateFile(name, access, 7, ref sa, create, 0x80, IntPtr.Zero);
    if (h == new IntPtr(-1)) throw new Win32Exception();
    return h;
  }

  public static int Run(string app, string line, string cwd, string log, long until) {
    Cut = "";
    IntPtr nul = Open("NUL", 0x80000000, 3), output = IntPtr.Zero, job = IntPtr.Zero;
    var pi = new ProcessInfo();
    try {
      output = Open(log, 0x40000000, 2);
      job = CreateJobObject(IntPtr.Zero, null);
      var limits = new ExtendedLimits();
      limits.basic.flags = 0x2000;
      if (job == IntPtr.Zero || !SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(typeof(ExtendedLimits)))) throw new Win32Exception();
      var si = new StartupInfo();
      si.cb = Marshal.SizeOf(typeof(StartupInfo));
      si.flags = 0x100;
      si.stdIn = nul; si.stdOut = output; si.stdErr = output;
      // suspended, with a console nobody sees
      if (!CreateProcess(app, new StringBuilder(line), IntPtr.Zero, IntPtr.Zero, true, 0x08000004, IntPtr.Zero, cwd, ref si, out pi)) throw new Win32Exception();
      if (!AssignProcessToJobObject(job, pi.process)) {
        var why = new Win32Exception();
        TerminateProcess(pi.process, 1);
        throw why;
      }
      ResumeThread(pi.thread);
      while (WaitForSingleObject(pi.process, 200) == 0x102) {
        if (!Alive) { Cut = "gone"; break; }
        if (Now > until) { Cut = "time"; break; }
      }
      uint code = 1;
      if (Cut == "") GetExitCodeProcess(pi.process, out code);
      // what the command left running would hold files of the next run
      TerminateJobObject(job, 1);
      var use = new Accounting();
      for (int i = 0; i < 1000; i++) {
        if (!QueryInformationJobObject(job, 1, out use, Marshal.SizeOf(typeof(Accounting)), IntPtr.Zero) || use.active == 0) break;
        Thread.Sleep(10);
      }
      return unchecked((int)code);
    } finally {
      foreach (var h in new[] { pi.thread, pi.process, job, output, nul })
        if (h != IntPtr.Zero) CloseHandle(h);
    }
  }

  // a folder's size, without what is behind its links, for `ms` at most:
  // negative when there was more to count
  public static long Size(string folder, long ms) {
    long total = 0, until = Now + ms;
    var left = new System.Collections.Generic.Stack<DirectoryInfo>();
    left.Push(new DirectoryInfo(folder));
    while (left.Count > 0) {
      if (Now > until) return -total;
      try {
        foreach (var e in left.Pop().EnumerateFileSystemInfos()) {
          if ((e.Attributes & FileAttributes.ReparsePoint) != 0) continue;
          var d = e as DirectoryInfo;
          if (d != null) left.Push(d); else total += ((FileInfo)e).Length;
        }
      } catch (Exception) { }
    }
    return total;
  }
}
'@

$script:Out = [Console]::OpenStandardOutput()
$script:Nonce = ''
$script:Git = ''
# on every call, so a run needs no `git config` of its own
$script:Settings = @('-c', 'core.longpaths=true', '-c', 'gc.autoDetach=false',
                     '-c', 'maintenance.autoDetach=false')
$script:Root = ''
$script:Until = [long]::MaxValue

function Send-Event($data) {
    $bytes = [Text.Encoding]::UTF8.GetBytes(
        $script:Nonce + ' ' + (ConvertTo-Json $data -Compress) + "`n")
    $script:Out.Write($bytes, 0, $bytes.Length)
    $script:Out.Flush()
}

# what keeps the tests from running: the `ended` event's reason
function Stop-Here([string]$why) { throw ('CANT ' + $why) }

function Assert-Here {
    if (-not [AIHive]::Alive) { Stop-Here 'the connection to this PC ended' }
}

function Join-Args($list) {
    ($list | ForEach-Object {
        if ($_ -match '[\s"]' -or $_ -eq '') {
            '"' + ($_ -replace '"', '\"') + '"'
        } else { $_ }
    }) -join ' '
}

function Invoke-Git([string]$cwd, [string[]]$list) {
    # {code, out}: git run like the tests are, so it ends with them
    $file = Join-Path $script:Root ('tmp\' + $PID + '.txt')
    $line = '"' + $script:Git + '" ' + (Join-Args ($script:Settings + $list))
    $code = [AIHive]::Run($script:Git, $line, $cwd, $file, $script:Until)
    if ([AIHive]::Cut -eq 'gone') { Assert-Here }
    if ([AIHive]::Cut) { Stop-Here 'the time limit ran out while Git worked' }
    $text = [IO.File]::ReadAllText($file)
    Remove-Item -LiteralPath $file -Force
    @{ code = $code; out = $text.Trim() }
}

function Use-Git([string]$cwd, [string[]]$list, [string]$doing) {
    $r = Invoke-Git $cwd $list
    if ($r.code -ne 0) {
        $said = @($r.out -split "`n" | Where-Object { $_.Trim() })
        Stop-Here ("$doing failed: " + ($said | Select-Object -Last 3))
    }
    $r.out
}

function Open-Lock([string]$path) {
    # the open file, or $null while another run has it. Windows closes it
    # when this process dies, so a crash never blocks a slot
    try {
        [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'None')
    } catch {
        $e = $_.Exception.GetBaseException()
        if (($e.HResult -band 0xFFFF) -notin 32, 33) { throw }
        $null
    }
}

function Wait-Project([string]$project) {
    # one run at a time changes a project's repository
    $until = [AIHive]::Now + 600000
    while ($true) {
        $lock = Open-Lock (Join-Path $project 'repo.lock')
        if ($lock) { return $lock }
        Assert-Here
        if ([AIHive]::Now -gt $until) {
            Stop-Here 'another run kept this project busy'
        }
        Start-Sleep -Milliseconds 300
    }
}

function Get-Hash([string]$text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $hash = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text))
    ([BitConverter]::ToString($hash) -replace '-', '').Substring(0, 16).ToLower()
}

function Remove-Old([string]$folder, [int]$keep) {
    Get-ChildItem -LiteralPath $folder -File |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -Skip $keep |
        ForEach-Object { try { $_.Delete() } catch { } }
}

function Initialize-Root {
    $root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'AIHiveTests'
    if ($env:LOCALAPPDATA) { $root = Join-Path $env:LOCALAPPDATA 'AIHiveTests' }
    $mark = Join-Path $root $MARKER
    if (-not (Test-Path -LiteralPath $mark)) {
        # the marker is looked for again: another first run may have just
        # made the folder, with the marker before anything else
        if ((Test-Path -LiteralPath $root) -and
                @(Get-ChildItem -LiteralPath $root -Force).Count -and
                -not (Test-Path -LiteralPath $mark)) {
            Stop-Here ("the folder $root on the test PC holds other files. " +
                       'Move them away, so AI Hive can use it')
        }
        [void][IO.Directory]::CreateDirectory($root)
        try {
            [IO.File]::WriteAllText($mark, "AI Hive runs tests in this folder.`r`n" +
                "Delete the whole folder to free its space.`r`n")
        } catch {
            if (-not (Test-Path -LiteralPath $mark)) { throw }
        }
    }
    foreach ($name in 'locks', 'projects', 'tmp') {
        [void][IO.Directory]::CreateDirectory((Join-Path $root $name))
    }
    $script:Root = $root
}

function Find-Git {
    $found = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($found) { $script:Git = $found.Source; return }
    # the SSH service keeps the PATH it started with
    foreach ($base in $env:ProgramFiles, "$env:LOCALAPPDATA\Programs") {
        $exe = Join-Path $base 'Git\cmd\git.exe'
        if (Test-Path -LiteralPath $exe) {
            $script:Git = $exe
            $env:PATH = (Split-Path $exe) + ';' + $env:PATH
            return
        }
    }
}

function Get-Free {
    (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($script:Root))).AvailableFreeSpace
}

function Send-Hello {
    $git = ''
    if ($script:Git) { $git = (Invoke-Git $script:Root @('--version')).out }
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    Send-Event @{
        event = 'hello'; git = $git; free = (Get-Free); folder = $script:Root
        size = [AIHive]::Size($script:Root, 8000)
        computer = $env:COMPUTERNAME
        admin = $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    }
}

function Send-Log([string]$path) {
    # the start and the end of a log, packed, in lines of a bearable length
    $f = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite')
    $packed = New-Object IO.MemoryStream
    $zip = New-Object IO.Compression.GZipStream($packed, [IO.Compression.CompressionMode]::Compress, $true)
    try {
        $buffer = New-Object byte[] $LOG_HALF
        $n = $f.Read($buffer, 0, $LOG_HALF)
        $zip.Write($buffer, 0, $n)
        if ($f.Length -gt $LOG_HALF) {
            if ($f.Length -gt 2 * $LOG_HALF) {
                $cut = [Text.Encoding]::ASCII.GetBytes("`n[...]`n")
                $zip.Write($cut, 0, $cut.Length)
                $f.Position = $f.Length - $LOG_HALF
            }
            while (($n = $f.Read($buffer, 0, $LOG_HALF)) -gt 0) {
                $zip.Write($buffer, 0, $n)
            }
        }
    } finally { $zip.Dispose(); $f.Dispose() }
    $text = [Convert]::ToBase64String($packed.ToArray())
    for ($at = 0; $at -lt $text.Length; $at += 32000) {
        Send-Event @{ event = 'log'
            data = $text.Substring($at, [Math]::Min(32000, $text.Length - $at)) }
    }
}

function Receive-Commit($ask, [string]$project, [string]$repo, [string]$bundle) {
    $lock = Wait-Project $project
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $repo 'HEAD'))) {
            [void](Use-Git $script:Root @('init', '--quiet', '--bare', $repo) 'making the repository')
        }
        $there = @('cat-file', '-e', ($ask.sha + '^{commit}'))
        if ((Invoke-Git $repo $there).code -eq 0) { return }
        # each tested commit has a ref named after it, newest first
        $refs = Use-Git $repo @('for-each-ref', '--sort=-creatordate',
            '--format=%(objectname)', 'refs/aihive') 'reading the repository'
        $have = @($refs -split '\s+' | Where-Object { $_ })
        Send-Event @{ event = 'need'
                      have = @($have | Select-Object -First $KEEP_COMMITS) }
        if (-not [AIHive]::WaitBundle()) { Assert-Here }
        [void](Use-Git $repo @('fetch', '--quiet', '--no-tags', $bundle,
            ('+HEAD:refs/aihive/' + $ask.sha)) 'storing the commit')
        $have | Select-Object -Skip $KEEP_COMMITS | ForEach-Object {
            [void](Invoke-Git $repo @('update-ref', '-d', ('refs/aihive/' + $_)))
        }
    } finally {
        $lock.Dispose()
        if (Test-Path -LiteralPath $bundle) { Remove-Item -LiteralPath $bundle -Force }
    }
}

function Get-Slot([int]$slots, [string]$project) {
    # the locks are for the whole PC, so "Tests at once" holds over every
    # project. A slot this project already used comes first
    $order = @(1..$slots | Sort-Object @{ Expression = {
        -not (Test-Path -LiteralPath (Join-Path $project "slot-$_\.git")) } }, { $_ })
    $until = [AIHive]::Now + $QUEUE_S * 1000
    $told = -1e9
    while ($true) {
        foreach ($n in $order) {
            $lock = Open-Lock (Join-Path $script:Root "locks\$n.lock")
            if ($lock) { return @{ n = $n; lock = $lock } }
        }
        Assert-Here
        if ([AIHive]::Now -gt $until) { Stop-Here 'no place came free in an hour' }
        if ([AIHive]::Now - $told -ge $QUEUED_EVERY_S * 1000) {
            Send-Event @{ event = 'queued' }
            $told = [AIHive]::Now
        }
        Start-Sleep -Milliseconds 500
    }
}

function Set-Slot($ask, [string]$project, [string]$repo, [string]$slot, [string]$stamp) {
    if (-not (Test-Path -LiteralPath (Join-Path $slot '.git'))) {
        if ((Test-Path -LiteralPath $slot) -and
                @(Get-ChildItem -LiteralPath $slot -Force).Count) {
            Stop-Here ("the folder $slot on the test PC is not a checkout any " +
                       'more. Delete it there, and the next run makes it again')
        }
        if (Test-Path -LiteralPath $stamp) { Remove-Item -LiteralPath $stamp -Force }
        $lock = Wait-Project $project
        try {
            # --force: the user may have deleted a slot git still lists
            [void](Use-Git $repo @('worktree', 'add', '--quiet', '--force',
                '--detach', $slot, $ask.sha) 'checking the commit out')
        } finally { $lock.Dispose() }
        return
    }
    # this run holds the slot, so a lock left there is a killed run's
    $dir = [IO.File]::ReadAllText((Join-Path $slot '.git')).Trim() -replace '^gitdir:\s*', ''
    $left = Join-Path $dir 'index.lock'
    if (Test-Path -LiteralPath $left) { Remove-Item -LiteralPath $left -Force }
    [void](Use-Git $slot @('reset', '--quiet', '--hard', $ask.sha) 'checking the commit out')
    # never -x: node_modules, .venv and a .env the user put here stay
    [void](Use-Git $slot @('clean', '-fdq') 'cleaning the slot')
}

function Invoke-Command-Here([string]$command, [string]$cwd, [string]$log) {
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $code = [AIHive]::Run($cmd, ('"' + $cmd + '" /d /s /c "' + $command + '"'),
                          $cwd, $log, $script:Until)
    if ([AIHive]::Cut -eq 'gone') { Assert-Here; Stop-Here 'the connection to this PC ended' }
    $code
}

# The program a command starts with, when this PC doesn't have it, or ''.
# cmd.exe ends with 1 for that, the same as for failed tests. Only the first
# one: whether cmd.exe got to a later one can't be told.
function Get-Missing([string]$command, [string]$cwd) {
    if ($command -notmatch '^\s*(?:"([^"]+)"|([^\s"&|<>]+))') { return '' }
    $name = "$($Matches[1])$($Matches[2])"
    # a variable, a bracket outside quotes, or what cmd.exe runs by itself
    if ($name -match '[%!*?]' -or "$($Matches[2])" -match '[\^()@;,=]' -or $name -match ('^(assoc|break|call|cd|chdir|cls|color|copy|date|del|dir|echo|' +
            'endlocal|erase|exit|for|ftype|goto|if|md|mkdir|mklink|move|path|pause|popd|prompt|pushd|rd|rem|ren|rename|' +
            'rmdir|set|setlocal|shift|start|time|title|type|ver|verify|vol)(\W|$)')) { return '' }
    $places = @($cwd)
    if ($name -notmatch '[\\/]') { $places += @($env:Path -split ';' | Where-Object { $_ }) }
    foreach ($place in $places) {
        foreach ($end in @('') + $env:PATHEXT.Split(';')) {
            # a place or name Windows can't read says nothing
            try { $file = [IO.Path]::Combine($place.Trim('"'), $name + $end) } catch { return '' }
            # Test-Path too: a Store alias is a link File.Exists can't follow
            if ([IO.File]::Exists($file) -or (Test-Path -LiteralPath $file -ErrorAction SilentlyContinue)) { return '' }
        }
    }
    $name
}

function Invoke-Tests($ask) {
    if ($ask.key -notmatch '^[0-9a-f]{12}$' -or $ask.sha -notmatch '^[0-9a-f]{40,64}$' -or
            -not $ask.command -or $ask.slots -notin 1..4 -or
            $ask.folder -match '(^|[\\/])\.\.([\\/]|$)|:|^[\\/]') {
        Stop-Here 'the helper was asked for something it does not do'
    }
    # the line endings this commit has on the user's PC
    if ($ask.autocrlf -in 'true', 'false', 'input') {
        $script:Settings += @('-c', ('core.autocrlf=' + $ask.autocrlf))
    }
    if (-not $script:Git) {
        Stop-Here 'Git for Windows is not installed on the test PC'
    }
    if ((Get-Free) -lt $MIN_FREE) {
        Stop-Here 'the test PC has less than 1 GB of free disk space'
    }
    $project = Join-Path $script:Root ('projects\' + $ask.key)
    foreach ($name in 'results', 'logs') {
        [void][IO.Directory]::CreateDirectory((Join-Path $project $name))
    }
    $what = Get-Hash ($ask.command + "`n" + $ask.prepare + "`n" + $ask.folder)
    $result = Join-Path $project ('results\' + $ask.sha + '-' + $what)
    if (Test-Path -LiteralPath $result) {
        return @{ result = 'passed'; cached = $true }
    }
    $repo = Join-Path $project 'repo.git'
    Receive-Commit $ask $project $repo $script:Bundle
    $place = Get-Slot $ask.slots $project
    try {
        [AIHive]::KeepAwake()
        $began = [AIHive]::Now
        $script:Until = $began + [long]$ask.limit * 1000
        $slow = "the time limit of $([Math]::Round($ask.limit / 60, 1)) minutes ran out"
        $slot = Join-Path $project ('slot-' + $place.n)
        $stamp = $slot + '.prepared'
        Send-Event @{ event = 'checkout' }
        Set-Slot $ask $project $repo $slot $stamp
        $cwd = $slot
        if ($ask.folder) { $cwd = Join-Path $slot $ask.folder }
        if (-not (Test-Path -LiteralPath $cwd -PathType Container)) {
            Stop-Here "this commit has no folder $($ask.folder)"
        }
        $name = [DateTime]::Now.ToString('yyyyMMdd-HHmmss') + '-' +
            $ask.sha.Substring(0, 8) + '-' + $place.n
        if ($ask.prepare) {
            $tree = Use-Git $slot @('ls-tree', '-r', '--full-tree', $ask.sha) 'reading the commit'
            $files = @($tree -split "`n" | Where-Object { $_ -match $DEPENDENCIES }) -join "`n"
            $want = Get-Hash ($ask.prepare + "`n" + $ask.folder + "`n" + $files)
            $had = ''
            if (Test-Path -LiteralPath $stamp) { $had = [IO.File]::ReadAllText($stamp) }
            if ($had -ne $want) {
                Send-Event @{ event = 'preparing' }
                if ($had) { Remove-Item -LiteralPath $stamp -Force }
                $log = Join-Path $project "logs\$name-prepare.log"
                $code = Invoke-Command-Here $ask.prepare $cwd $log
                if ([AIHive]::Cut -or $code -ne 0) {
                    $why = "the Prepare command failed (exit $code)"
                    if ([AIHive]::Cut) { $why = "$slow while the Prepare command ran" }
                    Send-Log $log
                    return @{ result = 'not run'; why = $why; log = $log }
                }
                # the next run's reset and clean take away what Git doesn't
                # ignore, so then Prepare has to run every time
                if (-not (Use-Git $slot @('status', '--porcelain') 'reading the slot')) {
                    [IO.File]::WriteAllText($stamp, $want)
                }
            }
        }
        Send-Event @{ event = 'running' }
        $log = Join-Path $project "logs\$name.log"
        $code = Invoke-Command-Here $ask.command $cwd $log
        $took = [Math]::Round(([AIHive]::Now - $began) / 1000)
        if ([AIHive]::Cut) {
            Send-Log $log
            return @{ result = 'not run'; why = $slow; log = $log }
        }
        if ($code -ne 0) {
            Send-Log $log
            $missing = ''
            if ($code -eq 1) { $missing = Get-Missing $ask.command $cwd }
            # 9009 is a batch file's own "not found", and Python's Store alias
            if ($missing -or $code -eq 9009) {
                $how = 'Install it there. If it is installed, restart that PC once, so SSH sees it'
                if ($missing -match '[\\/]') { $how = 'If it is made and not committed, such as a .venv, the Prepare command has to make it' }
                if (-not $missing) { $missing = 'a program the command needs' }
                return @{ result = 'not run'; log = $log
                          why = "$missing was not found on the test PC. $how" }
            }
            return @{ result = 'failed'; code = $code; log = $log; seconds = $took }
        }
        [IO.File]::WriteAllText($result, '')
        return @{ result = 'passed'; log = $log; seconds = $took }
    } finally {
        $place.lock.Dispose()
        Remove-Old (Join-Path $project 'logs') $KEEP_LOGS
        Remove-Old (Join-Path $project 'results') $KEEP_RESULTS
    }
}

$line = [AIHive]::ReadLine($In)
if ($null -eq $line) { exit 9 }
$ask = ConvertFrom-Json $line
if ($ask.nonce -notmatch '^[0-9a-f]{32}$') { exit 9 }
$script:Nonce = $ask.nonce
try {
    Initialize-Root
    $script:Bundle = Join-Path $script:Root "tmp\$PID.bundle"
    [AIHive]::Listen($In, $SILENCE_S, $script:Bundle)
    $env:GIT_TERMINAL_PROMPT = '0'
    Find-Git
    if ($ask.op -eq 'hello') {
        Send-Hello
    } else {
        $end = Invoke-Tests $ask
        $end.event = 'ended'
        Send-Event $end
    }
} catch {
    $why = $_.Exception.Message
    if ($why.StartsWith('CANT ')) { $why = $why.Substring(5) }
    else { $why = "the helper on the test PC failed: $why (line $($_.InvocationInfo.ScriptLineNumber))" }
    try { Send-Event @{ event = 'ended'; result = 'not run'; why = $why } } catch { }
}
# at once: a normal exit waits seconds for the thread that reads stdin
[Diagnostics.Process]::GetCurrentProcess().Kill()
