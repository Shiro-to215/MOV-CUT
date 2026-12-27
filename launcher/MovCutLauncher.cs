using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Windows.Forms;

internal static class MovCutLauncher
{
    [STAThread]
    private static void Main(string[] args)
    {
        string appDir = AppDomain.CurrentDomain.BaseDirectory;
        string runPy = Path.Combine(appDir, "run.py");
        if (!File.Exists(runPy))
        {
            MessageBox.Show(
                "run.py が見つかりません:\n" + runPy,
                "MOV-CUT",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return;
        }

        string exePath;
        string prefixArgs;
        if (!TryFindPython(appDir, out exePath, out prefixArgs))
        {
            MessageBox.Show(
                "Python (pythonw.exe / pyw.exe) が見つかりませんでした。\nPython 3 をインストールしてから再実行してください。",
                "MOV-CUT",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return;
        }

        var argBuilder = new StringBuilder();
        if (!string.IsNullOrEmpty(prefixArgs))
        {
            argBuilder.Append(prefixArgs).Append(' ');
        }
        argBuilder.Append(QuoteArg(runPy));
        if (args != null)
        {
            foreach (string arg in args)
            {
                argBuilder.Append(' ').Append(QuoteArg(arg));
            }
        }

        var psi = new ProcessStartInfo
        {
            FileName = exePath,
            Arguments = argBuilder.ToString(),
            WorkingDirectory = appDir,
            UseShellExecute = false,
            CreateNoWindow = true,
        };

        try
        {
            Process.Start(psi);
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "MOV-CUT の起動に失敗しました:\n" + ex.Message,
                "MOV-CUT",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
        }
    }

    private static bool TryFindPython(string appDir, out string exePath, out string prefixArgs)
    {
        prefixArgs = "";

        // 1. Local virtualenv inside repository
        string[] venvCandidates =
        {
            Path.Combine(appDir, ".venv", "Scripts", "pythonw.exe"),
            Path.Combine(appDir, "venv", "Scripts", "pythonw.exe"),
        };
        foreach (string cand in venvCandidates)
        {
            if (File.Exists(cand))
            {
                exePath = cand;
                return true;
            }
        }

        // 2. pythonw.exe on PATH
        string onPath = FindOnPath("pythonw.exe");
        if (onPath != null)
        {
            exePath = onPath;
            return true;
        }

        // 3. Per-user Python installs under %LOCALAPPDATA%\Programs\Python\Python3*
        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string pythonRoot = Path.Combine(localAppData, "Programs", "Python");
        if (Directory.Exists(pythonRoot))
        {
            string[] dirs = Directory.GetDirectories(pythonRoot, "Python3*")
                .OrderByDescending(d => d, StringComparer.OrdinalIgnoreCase)
                .ToArray();
            foreach (string dir in dirs)
            {
                string cand = Path.Combine(dir, "pythonw.exe");
                if (File.Exists(cand))
                {
                    exePath = cand;
                    return true;
                }
            }
        }

        // 4. pyw.exe launcher on PATH
        string pyw = FindOnPath("pyw.exe");
        if (pyw != null)
        {
            exePath = pyw;
            prefixArgs = "-3";
            return true;
        }

        exePath = null;
        return false;
    }

    private static string FindOnPath(string fileName)
    {
        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string part in pathEnv.Split(new[] { ';' }, StringSplitOptions.RemoveEmptyEntries))
        {
            string dir = part.Trim().Trim('"');
            if (dir.Length == 0) continue;
            try
            {
                string cand = Path.Combine(dir, fileName);
                if (File.Exists(cand)) return cand;
            }
            catch
            {
                // Ignore invalid PATH entries
            }
        }
        return null;
    }

    private static string QuoteArg(string value)
    {
        if (string.IsNullOrEmpty(value)) return "\"\"";
        return "\"" + value.Replace("\"", "\\\"") + "\"";
    }
}
