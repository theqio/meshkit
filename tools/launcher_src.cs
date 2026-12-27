using System;
using System.Diagnostics;
using System.IO;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace MeshKitLauncher
{
    static class Program
    {
        private const int DefaultPort = 8765;

        [STAThread]
        static void Main(string[] args)
        {
            int port = DefaultPort;
            bool noBrowser = false;
            string envPort = Environment.GetEnvironmentVariable("MESHKIT_PORT");
            int parsedPort;
            if (!string.IsNullOrEmpty(envPort) && int.TryParse(envPort, out parsedPort) && parsedPort > 0)
                port = parsedPort;

            foreach (string a in args)
            {
                if (a.Equals("--no-browser", StringComparison.OrdinalIgnoreCase))
                    noBrowser = true;
                else if (a.StartsWith("--port=", StringComparison.OrdinalIgnoreCase))
                {
                    int p;
                    if (int.TryParse(a.Substring(7), out p) && p > 0) port = p;
                }
            }

            string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
            string appDir = Path.Combine(root, "app");
            string serverPy = Path.Combine(appDir, "server.py");
            string ipcDir = Path.Combine(appDir, "ipc");
            string logPath = Path.Combine(ipcDir, "server_boot.log");
            string targetUrl = "http://127.0.0.1:" + port + "/scdm";

            if (!File.Exists(serverPy))
            {
                MessageBox.Show(
                    "未找到主程序文件：\n" + serverPy + "\n\n请重新运行 MeshKit_AI_Setup.exe 进行安装。",
                    "MeshKit AI 启动失败",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return;
            }

            if (!IsPortOpen(port, 300))
            {
                string pyExe = FindPython(root);
                if (string.IsNullOrEmpty(pyExe))
                {
                    MessageBox.Show(
                        "未找到内置 Python 运行环境（python\\pythonw.exe 或 python\\python.exe）。\n请重新运行 MeshKit_AI_Setup.exe 进行安装。",
                        "MeshKit AI 启动失败",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                    return;
                }

                try { Directory.CreateDirectory(ipcDir); } catch { }
                try
                {
                    File.WriteAllText(
                        logPath,
                        "[" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "] Launch: " + pyExe + " -u \"" + serverPy + "\" (port=" + port + ")\r\n",
                        Encoding.UTF8);
                }
                catch { }

                Process proc = null;
                try
                {
                    var psi = new ProcessStartInfo
                    {
                        FileName = pyExe,
                        Arguments = "-u \"" + serverPy + "\"",
                        WorkingDirectory = appDir,
                        UseShellExecute = false,
                        CreateNoWindow = true,
                        WindowStyle = ProcessWindowStyle.Hidden
                    };
                    psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                    psi.EnvironmentVariables["MESHKIT_ROOT"] = root;
                    psi.EnvironmentVariables["MESHKIT_PORT"] = port.ToString();
                    proc = Process.Start(psi);
                }
                catch (Exception ex)
                {
                    MessageBox.Show(
                        "启动后台服务失败：\n" + ex.Message + "\n\n路径：" + pyExe,
                        "MeshKit AI 启动失败",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                    return;
                }

                bool ready = false;
                for (int i = 0; i < 60; i++)
                {
                    Thread.Sleep(200);
                    if (IsPortOpen(port, 250))
                    {
                        ready = true;
                        break;
                    }
                    if (proc != null && proc.HasExited)
                        break;
                }

                if (!ready)
                {
                    string detail = "";
                    try
                    {
                        if (File.Exists(logPath))
                        {
                            detail = File.ReadAllText(logPath, Encoding.UTF8);
                            if (detail.Length > 800) detail = detail.Substring(detail.Length - 800);
                        }
                    }
                    catch { }
                    string exitInfo = (proc != null && proc.HasExited)
                        ? ("后台进程提前退出（ExitCode=" + proc.ExitCode + "）。")
                        : ("等待本地端口 127.0.0.1:" + port + " 超时（可能被本机防火墙/安全软件拦截或端口被占用）。");
                    MessageBox.Show(
                        "MeshKit AI 后台服务未能正常启动。\n\n" + exitInfo +
                        (string.IsNullOrWhiteSpace(detail) ? "" : ("\n\n日志片段：\n" + detail.Trim())) +
                        "\n\n完整日志：" + logPath,
                        "MeshKit AI 启动失败",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Warning);
                    return;
                }
            }

            if (!noBrowser)
            {
                try
                {
                    Process.Start(new ProcessStartInfo(targetUrl) { UseShellExecute = true });
                }
                catch (Exception ex)
                {
                    MessageBox.Show(
                        "后台服务已就绪，但自动打开浏览器失败：\n" + ex.Message + "\n\n请手动在浏览器访问：\n" + targetUrl,
                        "MeshKit AI",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information);
                }
            }
        }

        private static string FindPython(string root)
        {
            string[] cands = new string[]
            {
                Path.Combine(root, "python", "pythonw.exe"),
                Path.Combine(root, "python", "python.exe")
            };
            foreach (string c in cands)
            {
                if (File.Exists(c)) return c;
            }
            return null;
        }

        private static bool IsPortOpen(int port, int timeoutMs)
        {
            try
            {
                using (var client = new TcpClient())
                {
                    var ar = client.BeginConnect("127.0.0.1", port, null, null);
                    bool ok = ar.AsyncWaitHandle.WaitOne(timeoutMs, false);
                    if (ok && client.Connected)
                    {
                        client.EndConnect(ar);
                        return true;
                    }
                }
            }
            catch { }
            return false;
        }
    }
}
