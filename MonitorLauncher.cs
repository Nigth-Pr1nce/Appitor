using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class MonitorLauncher
{
    [STAThread]
    private static int Main()
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        string scriptPath = Path.Combine(baseDir, "Monitor.ps1");
        if (!File.Exists(scriptPath))
        {
            MessageBox.Show(
                "Не найден файл интерфейса управления:\n" + scriptPath,
                "Monitor",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }

        string systemPs = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.System),
            @"WindowsPowerShell\v1.0\powershell.exe"
        );
        string powershell = File.Exists(systemPs) ? systemPs : "powershell.exe";

        var psi = new ProcessStartInfo
        {
            FileName = powershell,
            Arguments = "-NoProfile -STA -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + scriptPath + "\"",
            WorkingDirectory = baseDir,
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden
        };

        try
        {
            Process.Start(psi);
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "Не удалось запустить Monitor:\n" + ex.Message,
                "Monitor",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }
    }
}
