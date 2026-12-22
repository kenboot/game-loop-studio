
// Compiled into both Setup.exe and uninstall.exe. All ownership decisions use the
// manifest from a completed installation, including hashes of the installed bytes.
static class InstallFiles
{
    const string Manifest = ".game-loop-studio.install";
    const string Signature = "Game Loop Studio installer v1";
    static readonly StringComparer Compare = StringComparer.OrdinalIgnoreCase;

    public sealed class Inventory
    {
        public readonly Dictionary<string, string> Hashes = new Dictionary<string, string>(Compare);
        public int Flags;
    }

    public static bool Legacy(string dir)
    {
        return !File.Exists(Path.Combine(dir, Manifest)) && File.Exists(Path.Combine(dir, Setup.App + ".exe"))
            && Directory.Exists(Path.Combine(dir, "runtime"));
    }

    public static string UpgradeLocation(string old, string version)
    {
        string suggestion = old + " " + version;
        for (int n = 1; ; n++)
        {
            string dir = n == 1 ? suggestion : suggestion + " (" + n + ")";
            if (File.Exists(dir)) continue;
            if (!Directory.Exists(dir) || Directory.GetFileSystemEntries(dir).Length == 0) return dir;
            if (File.Exists(Path.Combine(dir, Manifest)))
            {
                try { Read(dir); return dir; }
                catch (IOException) { }
                catch (InvalidDataException) { }
                catch (ArgumentException) { }
            }
        }
    }

    public static string Root(string path)
    {
        string full = Path.GetFullPath(path);
        if (Compare.Equals(full.TrimEnd('\\'), Path.GetPathRoot(full).TrimEnd('\\')))
            throw new IOException("请选择专用安装文件夹。");
        full = full.TrimEnd('\\');
        CheckLinks(full);
        return full;
    }

    static string Hash(byte[] bytes) { return BitConverter.ToString(bytes).Replace("-", ""); }
    // A scanner can hold a newly extracted EXE or DLL for a short time.
    // Fail closed on persistent locks and on permissions or content conflicts.
    static void RetrySharingViolation(Action operation)
    {
        for (int retry = 0; ; retry++)
        {
            try { operation(); return; }
            catch (IOException e)
            {
                int code = System.Runtime.InteropServices.Marshal.GetHRForException(e) & 65535;
                if ((code != 32 && code != 33) || retry >= 9) throw;
                Thread.Sleep(100 * (retry + 1));
            }
        }
    }

    static string HashFile(string path)
    {
        string result = null;
        RetrySharingViolation(delegate {
            using (SHA256 hash = SHA256.Create())
            using (Stream stream = File.OpenRead(path)) result = Hash(hash.ComputeHash(stream));
        });
        return result;
    }

    static void MoveFile(string source, string destination)
    {
        RetrySharingViolation(delegate { File.Move(source, destination); });
    }

    static string LockName(string root)
    {
        using (SHA256 hash = SHA256.Create())
            return @"Local\GameLoopStudio-" + Hash(hash.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
    }

    sealed class Lease : IDisposable
    {
        readonly Mutex mutex;
        public Lease(string name)
        {
            mutex = new Mutex(false, name);
            try { if (mutex.WaitOne(0)) return; }
            catch (AbandonedMutexException) { return; }
            mutex.Dispose();
            throw new IOException("这个目录正在安装或卸载，请稍后重试。");
        }
        public void Dispose() { mutex.ReleaseMutex(); mutex.Dispose(); }
    }
    public static IDisposable Lock(string root) { return new Lease(LockName(root)); }

    static void CheckLinks(string path)
    {
        for (string p = path; p != null; p = Path.GetDirectoryName(p))
        {
            try
            {
                if ((File.GetAttributes(p) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("安装路径包含链接，请选择普通目录：" + p);
            }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
        }
    }

    static string Relative(string value)
    {
        string path = value.Replace('/', '\\');
        foreach (string part in path.Split('\\'))
            if (part.Length == 0 || part == "." || part.EndsWith(".") || part.EndsWith(" ")
                || part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
                throw new InvalidDataException("清单中的文件路径无效：" + path);
        if (Compare.Equals(path, Manifest)) throw new InvalidDataException("清单文件名冲突。");
        return path;
    }

    public static Inventory Read(string root)
    {
        string path = Path.Combine(root, Manifest);
        CheckLinks(path);
        if (!File.Exists(path))
            throw new IOException("目录内已有文件，缺少安装清单。请保留原目录，改选新空文件夹安装；已有工作数据会继续使用。");
        string[] lines = File.ReadAllLines(path);
        Inventory files = new Inventory();
        Guid generation;
        if (lines.Length < 4 || lines[0] != Signature || !Guid.TryParse(lines[1], out generation)
            || !int.TryParse(lines[2], out files.Flags))
            throw new InvalidDataException("安装清单损坏，请保留此目录并改选空文件夹安装。");
        for (int i = 3; i < lines.Length; i++)
        {
            string[] pair = lines[i].Split('\t');
            if (pair.Length != 2 || !System.Text.RegularExpressions.Regex.IsMatch(pair[0], "^[A-F0-9]{64}$"))
                throw new InvalidDataException("安装清单中的文件摘要无效。");
            files.Hashes.Add(Relative(pair[1]), pair[0]);
        }
        if (!files.Hashes.ContainsKey("uninstall.exe") || !files.Hashes.ContainsKey(Setup.App + ".exe"))
            throw new InvalidDataException("安装清单缺少程序入口。");
        return files;
    }

    static void Write(string path, Inventory files)
    {
        using (StreamWriter writer = new StreamWriter(path, false, new UTF8Encoding(false)))
        {
            writer.WriteLine(Signature);
            writer.WriteLine(Guid.NewGuid().ToString("N"));
            writer.WriteLine(files.Flags);
            foreach (KeyValuePair<string, string> entry in files.Hashes)
                writer.WriteLine(entry.Value + "\t" + entry.Key);
        }
    }

    // A private staging directory on the target volume allows per-file renames and rollback.
    sealed class Changes : IDisposable
    {
        readonly string root, work;
        public readonly string Next;
        readonly List<string> saved = new List<string>(), placed = new List<string>();
        bool committed;
        public Changes(string root)
        {
            this.root = root;
            work = Path.Combine(root, ".gls-update-" + Guid.NewGuid().ToString("N"));
            Next = Path.Combine(work, "next");
            Directory.CreateDirectory(Next);
        }
        public void Save(string relative)
        {
            string original = Path.Combine(root, relative), backup = Path.Combine(work, "previous", relative);
            CheckLinks(original);
            Directory.CreateDirectory(Path.GetDirectoryName(backup));
            MoveFile(original, backup);
            saved.Add(relative);
        }
        public void Place(string relative)
        {
            string target = Path.Combine(root, relative);
            CheckLinks(target);
            Directory.CreateDirectory(Path.GetDirectoryName(target));
            MoveFile(Path.Combine(Next, relative), target);
            placed.Add(relative);
        }
        public void Commit() { committed = true; }
        public void Dispose()
        {
            if (!committed)
            {
                try
                {
                    for (int i = placed.Count - 1; i >= 0; i--)
                        RetrySharingViolation(delegate { File.Delete(Path.Combine(root, placed[i])); });
                    for (int i = saved.Count - 1; i >= 0; i--)
                        MoveFile(Path.Combine(work, "previous", saved[i]), Path.Combine(root, saved[i]));
                }
                catch (IOException e) { throw new IOException("未能完整回滚，原文件备份保留在 " + work, e); }
            }
            RetrySharingViolation(delegate {
                if (Directory.Exists(work)) Directory.Delete(work, true);
            });
        }
    }

    public static void Upgrade(string root, ZipArchive payload, int flags, Action register, Action<int,string> progress)
    {
        Directory.CreateDirectory(root);
        Inventory previous = Directory.GetFileSystemEntries(root).Length == 0 ? new Inventory() : Read(root);
        Inventory next = new Inventory();
        next.Flags = previous.Flags | flags;
        using (Changes changes = new Changes(root))
        {
            int n = 0;
            foreach (ZipArchiveEntry entry in payload.Entries)
            {
                if (entry.FullName.EndsWith("/")) continue;
                string relative = Relative(entry.FullName), staged = Path.Combine(changes.Next, relative);
                Directory.CreateDirectory(Path.GetDirectoryName(staged));
                using (Stream input = entry.Open())
                using (Stream output = File.Open(staged, FileMode.CreateNew)) input.CopyTo(output);
                next.Hashes.Add(relative, HashFile(staged));
                if (progress != null && ++n % 40 == 0)
                    progress(2 + n * 85 / payload.Entries.Count, "正在准备 " + relative);
            }
            if (!next.Hashes.ContainsKey(Setup.App + ".exe") || !next.Hashes.ContainsKey("uninstall.exe"))
                throw new InvalidDataException("安装包不完整。");
            Write(Path.Combine(changes.Next, Manifest), next);
            List<string> save = new List<string>(), place = new List<string>();
            foreach (KeyValuePair<string,string> entry in next.Hashes)
            {
                string file = Path.Combine(root, entry.Key), old;
                CheckLinks(file);
                if (Directory.Exists(file)) throw new IOException("目标位置已有同名文件夹：" + file);
                if (File.Exists(file))
                {
                    if (!previous.Hashes.TryGetValue(entry.Key, out old) || !Compare.Equals(HashFile(file), old))
                        throw new IOException("以下文件是额外添加或已改写的，请移出安装目录后重试：" + file);
                    if (Compare.Equals(entry.Value, old)) continue;
                    save.Add(entry.Key);
                }
                place.Add(entry.Key);
            }
            foreach (KeyValuePair<string,string> entry in previous.Hashes)
            {
                if (next.Hashes.ContainsKey(entry.Key)) continue;
                string file = Path.Combine(root, entry.Key);
                CheckLinks(file);
                if (File.Exists(file) && Compare.Equals(HashFile(file), entry.Value)) save.Add(entry.Key);
            }
            foreach (string file in save) changes.Save(file);
            foreach (string file in place) changes.Place(file);
            if (File.Exists(Path.Combine(root, Manifest))) changes.Save(Manifest);
            changes.Place(Manifest);
            register();
            changes.Commit();
        }
    }

    static void EmptyParents(string root, IEnumerable<string> paths)
    {
        SortedSet<string> dirs = new SortedSet<string>(Compare);
        foreach (string relative in paths)
            for (string p = Path.GetDirectoryName(Path.Combine(root, relative)); !Compare.Equals(p, root); p = Path.GetDirectoryName(p))
                dirs.Add(p);
        foreach (string p in dirs.Reverse())
        {
            CheckLinks(p);
            if (Directory.Exists(p) && Directory.GetFileSystemEntries(p).Length == 0) Directory.Delete(p);
        }
    }

    public static void Remove(string root, Inventory files)
    {
        string self = Path.Combine(root, "uninstall.exe");
        CheckLinks(self);
        string generation = HashFile(Path.Combine(root, Manifest));
        string selfHash = files.Hashes["uninstall.exe"];
        using (Changes changes = new Changes(root))
        {
            foreach (KeyValuePair<string,string> entry in files.Hashes)
            {
                if (Compare.Equals(entry.Key,"uninstall.exe")) continue;
                string path = Path.Combine(root, entry.Key);
                CheckLinks(path);
                if (File.Exists(path) && Compare.Equals(HashFile(path), entry.Value)) changes.Save(entry.Key);
            }
            // Windows locks a running executable. Only the two named files need delayed
            // removal. Compare the installation generation again in case of a reinstall.
            string cleanup = @"
$ErrorActionPreference='Stop'
function Digest($path) {
    $sha=[Security.Cryptography.SHA256]::Create()
    $stream=[IO.File]::OpenRead($path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','') }
    finally { $stream.Dispose(); $sha.Dispose() }
}
$p=Get-Process -Id ([int]$env:GLS_PARENT) -ErrorAction SilentlyContinue
if ($p) { $p.WaitForExit() }
$lock=New-Object Threading.Mutex($false, $env:GLS_MUTEX)
try { try { $null=$lock.WaitOne() } catch [Threading.AbandonedMutexException] {}
    $manifest=Join-Path $env:GLS_ROOT '.game-loop-studio.install'
    if ([IO.File]::Exists($manifest) -and (Digest $manifest) -eq $env:GLS_GENERATION) {
        $self=Join-Path $env:GLS_ROOT 'uninstall.exe'
        if ([IO.File]::Exists($self) -and (Digest $self) -eq $env:GLS_SELF_HASH) { [IO.File]::Delete($self) }
        [IO.File]::Delete($manifest)
        if ([IO.Directory]::GetFileSystemEntries($env:GLS_ROOT).Length -eq 0) { [IO.Directory]::Delete($env:GLS_ROOT) }
    }
} finally { $lock.ReleaseMutex(); $lock.Dispose() }";
            ProcessStartInfo info = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe"),
                "-NoProfile -NonInteractive -EncodedCommand " + Convert.ToBase64String(Encoding.Unicode.GetBytes(cleanup)));
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.WorkingDirectory = Path.GetTempPath();
            info.EnvironmentVariables["GLS_PARENT"] = Process.GetCurrentProcess().Id.ToString();
            info.EnvironmentVariables["GLS_MUTEX"] = LockName(root);
            info.EnvironmentVariables["GLS_ROOT"] = root;
            info.EnvironmentVariables["GLS_GENERATION"] = generation;
            info.EnvironmentVariables["GLS_SELF_HASH"] = selfHash;
            using (Process helper = Process.Start(info)) { }
            changes.Commit();
        }
        EmptyParents(root, files.Hashes.Keys);
    }

    public static void PurgeData(string path)
    {
        CheckLinks(path);
        foreach (string child in Directory.GetFileSystemEntries(path))
        {
            FileAttributes attrs = File.GetAttributes(child);
            if ((attrs & FileAttributes.Directory) != 0)
            {
                if ((attrs & FileAttributes.ReparsePoint) != 0) Directory.Delete(child);
                else PurgeData(child);
            }
            else File.Delete(child);
        }
        Directory.Delete(path);
    }
}
