Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerExe = Join-Path $ProjectRoot 'dist\MonitorLink\MonitorLink.exe'
if (-not (Test-Path -LiteralPath $ServerExe)) {
    $ServerExe = Join-Path $ProjectRoot 'MonitorLink\MonitorLink.exe'
}
$IconPath = Join-Path $ProjectRoot 'Monitor.ico'

$PanelCreated = $false
$PanelMutex = [System.Threading.Mutex]::new($true, 'Local\MonitorLink.Panel', [ref]$PanelCreated)
if (-not $PanelCreated) { $PanelMutex.Dispose(); return }

$uiSource = @'
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public sealed class BufferedPanel : Panel
{
    public BufferedPanel()
    {
        this.DoubleBuffered = true;
        this.ResizeRedraw = true;
        this.SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint, true);
        this.UpdateStyles();
    }
}

public sealed class BufferedFlowPanel : FlowLayoutPanel
{
    public BufferedFlowPanel()
    {
        this.DoubleBuffered = true;
        this.ResizeRedraw = true;
        this.SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint, true);
        this.UpdateStyles();
    }
}

public sealed class DarkMenuColorTable : ProfessionalColorTable
{
    public override Color MenuBorder { get { return Color.FromArgb(62, 76, 96); } }
    public override Color MenuItemBorder { get { return Color.FromArgb(82, 199, 243); } }
    public override Color MenuItemSelected { get { return Color.FromArgb(37, 56, 74); } }
    public override Color MenuItemSelectedGradientBegin { get { return Color.FromArgb(37, 56, 74); } }
    public override Color MenuItemSelectedGradientEnd { get { return Color.FromArgb(37, 56, 74); } }
    public override Color ToolStripDropDownBackground { get { return Color.FromArgb(24, 30, 39); } }
    public override Color ImageMarginGradientBegin { get { return Color.FromArgb(24, 30, 39); } }
    public override Color ImageMarginGradientMiddle { get { return Color.FromArgb(24, 30, 39); } }
    public override Color ImageMarginGradientEnd { get { return Color.FromArgb(24, 30, 39); } }
    public override Color SeparatorDark { get { return Color.FromArgb(52, 63, 78); } }
    public override Color SeparatorLight { get { return Color.FromArgb(52, 63, 78); } }
    public override Color CheckBackground { get { return Color.FromArgb(26, 92, 118); } }
    public override Color CheckSelectedBackground { get { return Color.FromArgb(34, 118, 148); } }
}

public static class MonitorWindowCapture
{
    [StructLayout(LayoutKind.Sequential)]
    private struct RECT { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsHungAppWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);

    [DllImport("user32.dll")]
    private static extern bool PrintWindow(IntPtr hWnd, IntPtr hdcBlt, uint nFlags);

    private const uint PW_RENDERFULLCONTENT = 2;

    private static readonly Dictionary<long, Bitmap> _cache = new Dictionary<long, Bitmap>();
    private static readonly Dictionary<string, Bitmap> _iconCache = new Dictionary<string, Bitmap>(StringComparer.OrdinalIgnoreCase);

    public static Bitmap GetAppIcon(string exePath)
    {
        if (string.IsNullOrWhiteSpace(exePath)) return null;
        Bitmap cached;
        if (_iconCache.TryGetValue(exePath, out cached)) return cached;
        try
        {
            if (!File.Exists(exePath)) return null;
            using (Icon ico = Icon.ExtractAssociatedIcon(exePath))
            {
                if (ico == null) return null;
                Bitmap bmp = new Bitmap(32, 32, PixelFormat.Format32bppArgb);
                using (Graphics g = Graphics.FromImage(bmp))
                {
                    g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    g.DrawIcon(ico, new Rectangle(0, 0, 32, 32));
                }
                _iconCache[exePath] = bmp;
                return bmp;
            }
        }
        catch
        {
            return null;
        }
    }

    public static Bitmap CaptureThumbnail(long handleValue, string exePath, int maxWidth, int maxHeight, out bool isLive)
    {
        isLive = false;
        IntPtr hwnd = new IntPtr(handleValue);
        if (hwnd == IntPtr.Zero || !IsWindow(hwnd)) return null;

        bool canCapture = !IsIconic(hwnd) && !IsHungAppWindow(hwnd);
        if (canCapture)
        {
            RECT rect;
            if (GetWindowRect(hwnd, out rect))
            {
                int w = rect.Right - rect.Left;
                int h = rect.Bottom - rect.Top;
                if (w > 16 && h > 16)
                {
                    try
                    {
                        using (Bitmap full = new Bitmap(w, h, PixelFormat.Format32bppPArgb))
                        {
                            bool printed;
                            using (Graphics g = Graphics.FromImage(full))
                            {
                                IntPtr hdc = g.GetHdc();
                                try { printed = PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT); }
                                finally { g.ReleaseHdc(hdc); }
                            }
                            if (printed && !IsUniformBlack(full))
                            {
                                float scale = Math.Min((float)maxWidth / w, (float)maxHeight / h);
                                int tw = Math.Max(1, (int)Math.Round(w * scale));
                                int th = Math.Max(1, (int)Math.Round(h * scale));
                                Bitmap thumb = new Bitmap(tw, th, PixelFormat.Format32bppArgb);
                                using (Graphics g = Graphics.FromImage(thumb))
                                {
                                    g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                                    g.PixelOffsetMode = PixelOffsetMode.HighQuality;
                                    g.SmoothingMode = SmoothingMode.AntiAlias;
                                    g.DrawImage(full, new Rectangle(0, 0, tw, th));
                                }
                                Bitmap old;
                                if (_cache.TryGetValue(handleValue, out old) && old != null) old.Dispose();
                                _cache[handleValue] = thumb;
                                isLive = true;
                                return thumb;
                            }
                        }
                    }
                    catch { }
                }
            }
        }

        Bitmap cached;
        if (_cache.TryGetValue(handleValue, out cached) && cached != null)
        {
            return cached;
        }
        return null;
    }

    private static bool IsUniformBlack(Bitmap bmp)
    {
        try
        {
            int sx = Math.Max(1, bmp.Width / 8);
            int sy = Math.Max(1, bmp.Height / 8);
            for (int y = sy / 2; y < bmp.Height; y += sy)
            {
                for (int x = sx / 2; x < bmp.Width; x += sx)
                {
                    Color c = bmp.GetPixel(x, y);
                    if (c.R > 6 || c.G > 6 || c.B > 6) return false;
                }
            }
            return true;
        }
        catch { return false; }
    }

    public static void PruneExcept(HashSet<long> alive)
    {
        var remove = new List<long>();
        foreach (var key in _cache.Keys)
        {
            if (!alive.Contains(key)) remove.Add(key);
        }
        foreach (var key in remove)
        {
            _cache[key].Dispose();
            _cache.Remove(key);
        }
    }

    public static void ClearAll()
    {
        foreach (var bmp in _cache.Values) bmp.Dispose();
        _cache.Clear();
        foreach (var bmp in _iconCache.Values) bmp.Dispose();
        _iconCache.Clear();
    }
}

public sealed class WindowCardControl : UserControl
{
    public long WindowHandle { get; set; }
    public string WindowTitle { get; set; }
    public string ProcessName { get; set; }
    public string ExePath { get; set; }
    public string DeviceName { get; set; }
    public string DisplayLabel { get; set; }
    public bool IsVirtual { get; set; }
    public bool IsMinimized { get; set; }
    public Bitmap Thumbnail { get; set; }
    public Bitmap AppIcon { get; set; }
    public bool IsSelected { get; set; }

    private bool _hovered;
    private Rectangle _menuButtonRect;

    public event EventHandler MenuButtonClicked;

    public WindowCardControl()
    {
        this.Size = new Size(286, 234);
        this.Margin = new Padding(8);
        this.BackColor = Color.FromArgb(24, 30, 39);
        this.Cursor = Cursors.Hand;
        this.DoubleBuffered = true;
        this.SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint, true);
        this.UpdateStyles();
    }

    protected override void OnMouseEnter(EventArgs e)
    {
        _hovered = true;
        Invalidate();
        base.OnMouseEnter(e);
    }

    protected override void OnMouseLeave(EventArgs e)
    {
        _hovered = false;
        Invalidate();
        base.OnMouseLeave(e);
    }

    protected override void OnMouseUp(MouseEventArgs e)
    {
        if (e.Button == MouseButtons.Left && _menuButtonRect.Contains(e.Location))
        {
            var handler = MenuButtonClicked;
            if (handler != null) handler(this, EventArgs.Empty);
            return;
        }
        base.OnMouseUp(e);
    }

    private static GraphicsPath RoundedRect(Rectangle r, int radius)
    {
        var path = new GraphicsPath();
        int d = radius * 2;
        path.AddArc(r.X, r.Y, d, d, 180, 90);
        path.AddArc(r.Right - d, r.Y, d, d, 270, 90);
        path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
        path.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
        path.CloseFigure();
        return path;
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        g.Clear(Parent != null ? Parent.BackColor : Color.FromArgb(16, 19, 24));

        Rectangle cardRect = new Rectangle(1, 1, Width - 3, Height - 3);
        Color cardFill = IsSelected
            ? Color.FromArgb(29, 44, 58)
            : (_hovered ? Color.FromArgb(30, 38, 49) : Color.FromArgb(24, 30, 39));
        Color borderColor = IsSelected
            ? Color.FromArgb(82, 199, 243)
            : (_hovered ? Color.FromArgb(78, 98, 122) : Color.FromArgb(44, 54, 68));
        float borderWidth = IsSelected ? 2.0f : 1.0f;

        using (var path = RoundedRect(cardRect, 10))
        using (var fill = new SolidBrush(cardFill))
        using (var pen = new Pen(borderColor, borderWidth))
        {
            g.FillPath(fill, path);
            g.DrawPath(pen, path);
        }

        // Window preview area inside the card
        Rectangle thumbArea = new Rectangle(10, 10, Width - 20, 158);
        using (var clip = RoundedRect(thumbArea, 6))
        using (var bg = new SolidBrush(Color.FromArgb(12, 16, 22)))
        {
            g.FillPath(bg, clip);
            Region oldClip = g.Clip;
            g.SetClip(clip, CombineMode.Intersect);
            if (Thumbnail != null)
            {
                float ratio = Math.Min((float)thumbArea.Width / Thumbnail.Width, (float)thumbArea.Height / Thumbnail.Height);
                int dw = Math.Max(1, (int)Math.Round(Thumbnail.Width * ratio));
                int dh = Math.Max(1, (int)Math.Round(Thumbnail.Height * ratio));
                int dx = thumbArea.X + (thumbArea.Width - dw) / 2;
                int dy = thumbArea.Y + (thumbArea.Height - dh) / 2;
                g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                g.DrawImage(Thumbnail, dx, dy, dw, dh);
                if (IsMinimized)
                {
                    using (var dim = new SolidBrush(Color.FromArgb(95, 10, 14, 20)))
                    {
                        g.FillRectangle(dim, thumbArea);
                    }
                }
            }
            else
            {
                if (AppIcon != null)
                {
                    int iconSize = 48;
                    g.DrawImage(AppIcon, thumbArea.X + (thumbArea.Width - iconSize) / 2, thumbArea.Y + (thumbArea.Height - iconSize) / 2 - 10, iconSize, iconSize);
                }
                string fallbackText = IsMinimized ? "Свёрнуто" : "Нет предпросмотра";
                using (var font = new Font("Segoe UI", 8.5f))
                using (var brush = new SolidBrush(Color.FromArgb(145, 160, 178)))
                using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
                {
                    g.DrawString(fallbackText, font, brush, new RectangleF(thumbArea.X, thumbArea.Y + thumbArea.Height / 2f + 22, thumbArea.Width, 22), sf);
                }
            }
            g.Clip = oldClip;
        }
        using (var border = RoundedRect(thumbArea, 6))
        using (var pen = new Pen(Color.FromArgb(52, 63, 78), 1f))
        {
            g.DrawPath(pen, border);
        }

        // Top-right badge for current display
        string badgeText = string.IsNullOrEmpty(DisplayLabel) ? "вне экранов" : DisplayLabel;
        using (var badgeFont = new Font("Segoe UI Semibold", 7.8f))
        {
            SizeF sz = g.MeasureString(badgeText, badgeFont);
            int bw = (int)Math.Ceiling(sz.Width) + 12;
            int bh = 20;
            Rectangle badgeRect = new Rectangle(thumbArea.Right - bw - 6, thumbArea.Y + 6, bw, bh);
            Color badgeFill = IsVirtual ? Color.FromArgb(225, 21, 118, 150) : Color.FromArgb(215, 36, 45, 58);
            Color badgeTextColor = IsVirtual ? Color.White : Color.FromArgb(220, 230, 242);
            using (var bp = RoundedRect(badgeRect, 5))
            using (var bb = new SolidBrush(badgeFill))
            using (var tb = new SolidBrush(badgeTextColor))
            using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
            {
                g.FillPath(bb, bp);
                g.DrawString(badgeText, badgeFont, tb, badgeRect, sf);
            }
        }

        if (IsMinimized)
        {
            using (var pillFont = new Font("Segoe UI Semibold", 7.5f))
            {
                string pill = "Свёрнуто";
                SizeF psz = g.MeasureString(pill, pillFont);
                Rectangle pr = new Rectangle(thumbArea.X + 6, thumbArea.Y + 6, (int)Math.Ceiling(psz.Width) + 10, 19);
                using (var pp = RoundedRect(pr, 4))
                using (var pb = new SolidBrush(Color.FromArgb(210, 68, 56, 32)))
                using (var tb = new SolidBrush(Color.FromArgb(255, 224, 150)))
                using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
                {
                    g.FillPath(pb, pp);
                    g.DrawString(pill, pillFont, tb, pr, sf);
                }
            }
        }

        // Caption underneath the window preview
        int capTop = thumbArea.Bottom + 10;
        int textLeft = 12;
        if (AppIcon != null)
        {
            g.DrawImage(AppIcon, new Rectangle(12, capTop + 2, 22, 22));
            textLeft = 40;
        }

        _menuButtonRect = new Rectangle(Width - 40, capTop + 16, 28, 26);
        int titleWidth = Width - textLeft - 44;

        using (var titleFont = new Font("Segoe UI Semibold", 9.5f))
        using (var titleBrush = new SolidBrush(Color.FromArgb(241, 245, 249)))
        using (var sf = new StringFormat { Trimming = StringTrimming.EllipsisCharacter, FormatFlags = StringFormatFlags.NoWrap })
        {
            g.DrawString(WindowTitle ?? "", titleFont, titleBrush, new RectangleF(textLeft, capTop, Math.Max(20, titleWidth), 22), sf);
        }

        string subLine = string.IsNullOrEmpty(ProcessName) ? badgeText : (ProcessName + "  ·  " + badgeText);
        using (var subFont = new Font("Segoe UI", 8.5f))
        using (var subBrush = new SolidBrush(Color.FromArgb(148, 163, 184)))
        using (var sf = new StringFormat { Trimming = StringTrimming.EllipsisCharacter, FormatFlags = StringFormatFlags.NoWrap })
        {
            g.DrawString(subLine, subFont, subBrush, new RectangleF(textLeft, capTop + 23, Math.Max(20, titleWidth), 20), sf);
        }

        // Menu button "⋯"
        using (var mp = RoundedRect(_menuButtonRect, 6))
        using (var mb = new SolidBrush(_hovered || IsSelected ? Color.FromArgb(46, 58, 74) : Color.FromArgb(34, 42, 54)))
        using (var mf = new Font("Segoe UI Semibold", 11f))
        using (var mt = new SolidBrush(Color.FromArgb(220, 232, 245)))
        using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
        {
            g.FillPath(mb, mp);
            g.DrawString("⋯", mf, mt, _menuButtonRect, sf);
        }
    }
}
'@
Add-Type -TypeDefinition $uiSource -ReferencedAssemblies System.Windows.Forms, System.Drawing

$ServerUrl = 'http://127.0.0.1:8765'
$ControlHeader = 'local-panel'

function Invoke-MonitorApi([string]$Path, [object]$Body = $null) {
    $headers = @{ 'X-MonitorLink-Control' = $ControlHeader }
    if ($null -eq $Body) {
        return Invoke-RestMethod -Uri ($ServerUrl + $Path) -Headers $headers -Method Get -TimeoutSec 15
    }
    $json = ConvertTo-Json -InputObject $Body -Compress
    $Timeout = if ($Path -eq '/api/control/display') {
        switch ($Body.action) { 'add' { 90 } 'close' { 30 } default { 15 } }
    } else { 15 }
    return Invoke-RestMethod -Uri ($ServerUrl + $Path) -Headers $headers -Method Post -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec $Timeout
}

function Invoke-MonitorImage([string]$DeviceName) {
    $client = New-Object System.Net.WebClient
    $client.Headers['X-MonitorLink-Control'] = $ControlHeader
    try { return $client.DownloadData($ServerUrl + '/api/control/preview?deviceName=' + [uri]::EscapeDataString($DeviceName)) }
    finally { $client.Dispose() }
}

function Ensure-MonitorLink {
    try { $null = Invoke-MonitorApi '/api/control/state'; return } catch { }
    if (Test-Path -LiteralPath $ServerExe) {
        $Server = Start-Process -FilePath $ServerExe -ArgumentList @('--panel-pid', $PID) -WorkingDirectory (Split-Path -Parent $ServerExe) -WindowStyle Hidden -PassThru
    } else {
        $ServerScript = Join-Path $ProjectRoot 'host\server.py'
        $VenvPythonW = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
        $VenvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
        $PyExe = if (Test-Path -LiteralPath $VenvPythonW) { $VenvPythonW } elseif (Test-Path -LiteralPath $VenvPython) { $VenvPython } else { $null }
        if (-not $PyExe -or -not (Test-Path -LiteralPath $ServerScript)) {
            throw "Не найден сервер MonitorLink: $ServerExe. Запустите run-windows.ps1 или build-windows.ps1."
        }
        $Server = Start-Process -FilePath $PyExe -ArgumentList @('-u', $ServerScript, '--panel-pid', $PID) -WorkingDirectory $ProjectRoot -WindowStyle Hidden -PassThru
    }
    try {
        for ($Attempt = 0; $Attempt -lt 20 -and -not $Server.HasExited; $Attempt++) {
            try { $null = Invoke-MonitorApi '/api/control/state'; return } catch { Start-Sleep -Milliseconds 250 }
        }
        throw 'MonitorLink не запустился.'
    } finally { $Server.Dispose() }
}

function New-FlatButton([string]$Text, [int]$Width, [int]$Height = 38) {
    $b = New-Object System.Windows.Forms.Button
    $b.Text = $Text; $b.Width = $Width; $b.Height = $Height; $b.FlatStyle = 'Flat'
    $b.FlatAppearance.BorderColor = [System.Drawing.Color]::FromArgb(68, 82, 101)
    $b.BackColor = [System.Drawing.Color]::FromArgb(29, 36, 46)
    $b.ForeColor = [System.Drawing.Color]::FromArgb(241, 245, 249)
    $b.Cursor = 'Hand'
    return $b
}

function Format-DisplayKind($d) {
    if ($d.isVirtual) { return 'iPad' }
    if ($d.primary) { return 'основной' }
    return 'монитор'
}

function Format-DisplayListLine($d) {
    $kind = Format-DisplayKind $d
    return ('{0}  ·  {1}×{2}  ·  ({3},{4})  ·  {5}' -f $kind, $d.width, $d.height, $d.left, $d.top, $d.deviceName)
}

$form = New-Object System.Windows.Forms.Form
$form.Text = 'Monitor — управление экранами и окнами'
$form.Size = New-Object System.Drawing.Size(1160, 910)
$form.MinimumSize = New-Object System.Drawing.Size(920, 740)
$form.StartPosition = 'CenterScreen'
$form.BackColor = [System.Drawing.Color]::FromArgb(16, 19, 24)
$form.ForeColor = [System.Drawing.Color]::FromArgb(241, 245, 249)
$form.Font = New-Object System.Drawing.Font('Segoe UI', 10)
if (Test-Path -LiteralPath $IconPath) {
    try { $form.Icon = New-Object System.Drawing.Icon($IconPath) } catch { }
}
$form.GetType().GetProperty('DoubleBuffered', [System.Reflection.BindingFlags]'Instance,NonPublic').SetValue($form, $true, $null)

$root = New-Object System.Windows.Forms.TableLayoutPanel
$root.Dock = 'Fill'; $root.Padding = New-Object System.Windows.Forms.Padding(18); $root.ColumnCount = 1; $root.RowCount = 4
$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 62)))
$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 96)))
$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100)))
$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 44)))
$form.Controls.Add($root)

$title = New-Object System.Windows.Forms.Label
$title.Text = 'Monitor   /   рабочее пространство iPad'
$title.Dock = 'Fill'; $title.ForeColor = [System.Drawing.Color]::FromArgb(82, 199, 243)
$title.Font = New-Object System.Drawing.Font('Segoe UI Semibold', 20)
$title.TextAlign = 'MiddleLeft'; $root.Controls.Add($title, 0, 0)

$info = New-Object System.Windows.Forms.TableLayoutPanel
$info.Dock = 'Fill'; $info.ColumnCount = 5; $info.RowCount = 2; $info.Padding = New-Object System.Windows.Forms.Padding(12)
$info.BackColor = [System.Drawing.Color]::FromArgb(25, 31, 39)
foreach ($width in @(150, 210, 80, 110)) { $info.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Absolute, $width))) }
$info.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, 100)))
$info.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 32)))
$info.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 32)))
$root.Controls.Add($info, 0, 1)
$status = New-Object System.Windows.Forms.Label; $status.Text = 'Проверяем MonitorLink…'; $status.Dock = 'Fill'; $status.AutoEllipsis = $true
$info.Controls.Add($status, 0, 0); $info.SetColumnSpan($status, 5)
$urlLabel = New-Object System.Windows.Forms.Label; $urlLabel.Text = 'Локальная сеть'; $urlLabel.Dock = 'Fill'; $urlLabel.TextAlign = 'MiddleLeft'; $info.Controls.Add($urlLabel, 0, 1)
$url = New-Object System.Windows.Forms.LinkLabel; $url.Text = '—'; $url.Dock = 'Fill'; $url.TextAlign = 'MiddleLeft'; $url.AutoEllipsis = $true; $url.LinkColor = [System.Drawing.Color]::FromArgb(82, 199, 243); $info.Controls.Add($url, 1, 1)
$codeCaption = New-Object System.Windows.Forms.Label; $codeCaption.Text = 'Код'; $codeCaption.Dock = 'Fill'; $codeCaption.TextAlign = 'MiddleRight'; $info.Controls.Add($codeCaption, 2, 1)
$code = New-Object System.Windows.Forms.Label; $code.Text = '—'; $code.Dock = 'Fill'; $code.TextAlign = 'MiddleCenter'; $code.ForeColor = [System.Drawing.Color]::FromArgb(82, 199, 243); $code.Font = New-Object System.Drawing.Font('Consolas', 17, [System.Drawing.FontStyle]::Bold); $info.Controls.Add($code, 3, 1)
$copyCode = New-FlatButton 'Копировать код' 140 32; $copyCode.Anchor = 'Right'; $info.Controls.Add($copyCode, 4, 1)

$tabs = New-Object System.Windows.Forms.TabControl
$tabs.Dock = 'Fill'; $tabs.Font = New-Object System.Drawing.Font('Segoe UI', 10)
$root.Controls.Add($tabs, 0, 2)
$screenTab = New-Object System.Windows.Forms.TabPage; $screenTab.Text = 'Экраны'; $screenTab.BackColor = [System.Drawing.Color]::FromArgb(16, 19, 24); $screenTab.ForeColor = $form.ForeColor
$windowTab = New-Object System.Windows.Forms.TabPage; $windowTab.Text = 'Окна и приложения'; $windowTab.BackColor = $screenTab.BackColor; $windowTab.ForeColor = $form.ForeColor
$tabs.TabPages.AddRange(@($screenTab, $windowTab))

# ---- Tab 1: Displays ----
$screenLayout = New-Object System.Windows.Forms.TableLayoutPanel
$screenLayout.Dock = 'Fill'; $screenLayout.Padding = New-Object System.Windows.Forms.Padding(10); $screenLayout.ColumnCount = 1; $screenLayout.RowCount = 5
$screenLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 270)))
$screenLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100)))
$screenLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 48)))
$screenLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 48)))
$screenLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 48)))
$screenTab.Controls.Add($screenLayout)

$visualSplit = New-Object System.Windows.Forms.SplitContainer
$visualSplit.Dock = 'Fill'; $visualSplit.SplitterDistance = 470; $visualSplit.BackColor = $screenLayout.BackColor; $visualSplit.BorderStyle = 'FixedSingle'
$screenLayout.Controls.Add($visualSplit, 0, 0)
$mapPanel = New-Object BufferedPanel
$mapPanel.Dock = 'Fill'; $mapPanel.BackColor = [System.Drawing.Color]::FromArgb(20, 26, 34); $mapPanel.Padding = New-Object System.Windows.Forms.Padding(8)
$visualSplit.Panel1.Controls.Add($mapPanel)
$mapTitle = New-Object System.Windows.Forms.Label; $mapTitle.Text = 'РАСПОЛОЖЕНИЕ'; $mapTitle.Dock = 'Top'; $mapTitle.Height = 28; $mapTitle.ForeColor = [System.Drawing.Color]::FromArgb(150, 164, 180); $mapTitle.Font = New-Object System.Drawing.Font('Segoe UI Semibold', 9)
$mapPanel.Controls.Add($mapTitle)
$previewHost = New-Object System.Windows.Forms.TableLayoutPanel
$previewHost.Dock = 'Fill'; $previewHost.RowCount = 3; $previewHost.ColumnCount = 1; $previewHost.Padding = New-Object System.Windows.Forms.Padding(8)
$previewHost.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 34)))
$previewHost.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100)))
$previewHost.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 24)))
$visualSplit.Panel2.Controls.Add($previewHost)
$previewHeader = New-Object System.Windows.Forms.FlowLayoutPanel; $previewHeader.Dock = 'Fill'; $previewHeader.WrapContents = $false
$previewHost.Controls.Add($previewHeader, 0, 0)
$previewCaption = New-Object System.Windows.Forms.Label; $previewCaption.Text = 'ПРЕДПРОСМОТР'; $previewCaption.AutoSize = $true; $previewCaption.Padding = New-Object System.Windows.Forms.Padding(0, 7, 8, 0); $previewCaption.ForeColor = [System.Drawing.Color]::FromArgb(150, 164, 180); $previewHeader.Controls.Add($previewCaption)
$previewScreen = New-Object System.Windows.Forms.ComboBox; $previewScreen.DropDownStyle = 'DropDownList'; $previewScreen.Width = 190; $previewHeader.Controls.Add($previewScreen)
$previewScreen.DisplayMember = 'label'
$previewEnabled = New-Object System.Windows.Forms.CheckBox; $previewEnabled.Text = 'Обновлять при фокусе'; $previewEnabled.Checked = $true; $previewEnabled.AutoSize = $true; $previewEnabled.Padding = New-Object System.Windows.Forms.Padding(4, 5, 0, 0); $previewHeader.Controls.Add($previewEnabled)
$preview = New-Object System.Windows.Forms.PictureBox; $preview.Dock = 'Fill'; $preview.BackColor = [System.Drawing.Color]::FromArgb(8, 11, 15); $preview.SizeMode = 'Zoom'; $previewHost.Controls.Add($preview, 0, 1)
$previewStatus = New-Object System.Windows.Forms.Label; $previewStatus.Text = 'Кадр обновляется, пока окно Monitor в фокусе'; $previewStatus.Dock = 'Fill'; $previewStatus.ForeColor = [System.Drawing.Color]::FromArgb(150, 164, 180); $previewHost.Controls.Add($previewStatus, 0, 2)

$displayList = New-Object System.Windows.Forms.ListBox
$displayList.Dock = 'Fill'; $displayList.BackColor = [System.Drawing.Color]::FromArgb(25, 31, 39); $displayList.ForeColor = $form.ForeColor; $displayList.BorderStyle = 'FixedSingle'
$screenLayout.Controls.Add($displayList, 0, 1)
$orderPanel = New-Object System.Windows.Forms.FlowLayoutPanel; $orderPanel.Dock = 'Fill'; $orderPanel.WrapContents = $false
$screenLayout.Controls.Add($orderPanel, 0, 2)
$moveLeftButton = New-FlatButton '← Порядок влево' 180; $moveRightButton = New-FlatButton 'Порядок вправо →' 180; $applyOrderButton = New-FlatButton 'Применить порядок' 210
$orderPanel.Controls.AddRange(@($moveLeftButton, $moveRightButton, $applyOrderButton))
$positionPanel = New-Object System.Windows.Forms.FlowLayoutPanel; $positionPanel.Dock = 'Fill'; $positionPanel.WrapContents = $false
$screenLayout.Controls.Add($positionPanel, 0, 3)
$leftButton = New-FlatButton '← Виртуальный слева' 250; $rightButton = New-FlatButton 'Виртуальный справа →' 250
$positionPanel.Controls.AddRange(@($leftButton, $rightButton))
$screenActions = New-Object System.Windows.Forms.FlowLayoutPanel; $screenActions.Dock = 'Fill'; $screenActions.WrapContents = $false
$screenLayout.Controls.Add($screenActions, 0, 4)
$addButton = New-FlatButton '+ Добавить экран' 220; $closeButton = New-FlatButton 'Закрыть экран' 200
$screenActions.Controls.AddRange(@($addButton, $closeButton))

# ---- Tab 2: Visual Window Gallery with Per-Monitor Context Menu ----
$windowLayout = New-Object System.Windows.Forms.TableLayoutPanel
$windowLayout.Dock = 'Fill'; $windowLayout.Padding = New-Object System.Windows.Forms.Padding(12); $windowLayout.ColumnCount = 1; $windowLayout.RowCount = 4
$windowLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 50)))
$windowLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100)))
$windowLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 48)))
$windowLayout.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 46)))
$windowTab.Controls.Add($windowLayout)

$windowToolbar = New-Object System.Windows.Forms.FlowLayoutPanel; $windowToolbar.Dock = 'Fill'; $windowToolbar.WrapContents = $false
$windowLayout.Controls.Add($windowToolbar, 0, 0)
$windowHint = New-Object System.Windows.Forms.Label
$windowHint.Text = 'ПКМ или «⋯» по окну — выбрать монитор  ·  Двойной клик — на iPad / основной'
$windowHint.AutoSize = $true; $windowHint.Padding = New-Object System.Windows.Forms.Padding(2, 9, 14, 0)
$windowHint.ForeColor = [System.Drawing.Color]::FromArgb(150, 164, 180)
$windowToolbar.Controls.Add($windowHint)
$refreshWindows = New-FlatButton 'Обновить окна' 160 36
$windowToolbar.Controls.Add($refreshWindows)

$windowGallery = New-Object BufferedFlowPanel
$windowGallery.Dock = 'Fill'
$windowGallery.AutoScroll = $true
$windowGallery.WrapContents = $true
$windowGallery.Padding = New-Object System.Windows.Forms.Padding(8)
$windowGallery.BackColor = [System.Drawing.Color]::FromArgb(13, 16, 21)
$windowGallery.BorderStyle = 'FixedSingle'
$windowLayout.Controls.Add($windowGallery, 0, 1)

$windowEmptyLabel = New-Object System.Windows.Forms.Label
$windowEmptyLabel.Text = 'Открытые окна приложений не найдены'
$windowEmptyLabel.AutoSize = $true
$windowEmptyLabel.Padding = New-Object System.Windows.Forms.Padding(16)
$windowEmptyLabel.ForeColor = [System.Drawing.Color]::FromArgb(140, 155, 175)

$windowContextMenu = New-Object System.Windows.Forms.ContextMenuStrip
$windowContextMenu.Renderer = New-Object System.Windows.Forms.ToolStripProfessionalRenderer((New-Object DarkMenuColorTable))
$windowContextMenu.BackColor = [System.Drawing.Color]::FromArgb(24, 30, 39)
$windowContextMenu.ForeColor = [System.Drawing.Color]::FromArgb(241, 245, 249)
$windowContextMenu.Font = New-Object System.Drawing.Font('Segoe UI', 9.5)

$windowAction = New-Object System.Windows.Forms.FlowLayoutPanel; $windowAction.Dock = 'Fill'; $windowAction.WrapContents = $false
$windowLayout.Controls.Add($windowAction, 0, 2)
$toVirtualButton = New-FlatButton 'Переместить на iPad' 210; $toPrimaryButton = New-FlatButton 'На основной экран' 200; $rescueButton = New-FlatButton 'Найти потерянные окна' 220
$windowAction.Controls.AddRange(@($toVirtualButton, $toPrimaryButton, $rescueButton))
$moveAllButton = New-FlatButton 'Разместить все окна на основном экране' 340
$windowLayout.Controls.Add($moveAllButton, 0, 3)

# ---- Footer ----
$footer = New-Object System.Windows.Forms.FlowLayoutPanel; $footer.Dock = 'Fill'; $footer.WrapContents = $false
$settingsButton = New-FlatButton 'Параметры дисплея Windows' 220 34; $openButton = New-FlatButton 'Открыть страницу iPad' 190 34; $refreshState = New-FlatButton 'Обновить экраны' 150 34
$footer.Controls.AddRange(@($settingsButton, $openButton, $refreshState))
$root.Controls.Add($footer, 0, 3)

$script:CurrentState = $null
$script:OrderedDisplays = @()
$script:WindowRows = @()
$script:WindowCards = @{}
$script:SelectedWindowHandle = [long]0
$script:PreviewDeviceName = ''
$script:MapHits = @()
$script:LastStateRefresh = [datetime]::MinValue
$script:LastWindowRefresh = [datetime]::MinValue
$script:LastPreviewRefresh = [datetime]::MinValue
$script:LastDisplayKey = ''
$script:SuppressPreviewSelect = $false

function Select-WindowCard([long]$Handle) {
    $script:SelectedWindowHandle = $Handle
    foreach ($card in $script:WindowCards.Values) {
        $selected = ($card.WindowHandle -eq $Handle)
        if ($card.IsSelected -ne $selected) {
            $card.IsSelected = $selected
            $card.Invalidate()
        }
    }
}

function Move-WindowByHandle([long]$Handle, [string]$DeviceName) {
    if ($Handle -le 0 -or -not $DeviceName) { return }
    try {
        $result = Invoke-MonitorApi '/api/control/window' @{ action = 'move'; handle = [long]$Handle; deviceName = $DeviceName }
        $status.Text = [string]$result.message
        Refresh-WindowList -CaptureThumbnails $true
    } catch {
        [System.Windows.Forms.MessageBox]::Show($_.Exception.Message, 'Перемещение окна', 'OK', 'Error') | Out-Null
    }
}

function Open-WindowMonitorMenu([WindowCardControl]$Card, [System.Drawing.Point]$ScreenPoint) {
    Select-WindowCard $Card.WindowHandle
    $windowContextMenu.Items.Clear()
    $header = New-Object System.Windows.Forms.ToolStripMenuItem
    $shortTitle = if ($Card.WindowTitle.Length -gt 34) { $Card.WindowTitle.Substring(0, 34) + '…' } else { $Card.WindowTitle }
    $header.Text = $shortTitle
    $header.Enabled = $false
    $header.ForeColor = [System.Drawing.Color]::FromArgb(148, 163, 184)
    $windowContextMenu.Items.Add($header) | Out-Null
    $windowContextMenu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator)) | Out-Null

    if ($script:OrderedDisplays.Count -eq 0) {
        $noneItem = New-Object System.Windows.Forms.ToolStripMenuItem
        $noneItem.Text = 'Нет активных мониторов'
        $noneItem.Enabled = $false
        $windowContextMenu.Items.Add($noneItem) | Out-Null
    } else {
        foreach ($d in $script:OrderedDisplays) {
            $kind = Format-DisplayKind $d
            $item = New-Object System.Windows.Forms.ToolStripMenuItem
            $item.Text = ('Переместить на: {0} ({1}×{2})  [{3}]' -f $kind, $d.width, $d.height, $d.deviceName)
            $item.ForeColor = [System.Drawing.Color]::FromArgb(241, 245, 249)
            $item.Checked = ([string]$Card.DeviceName -eq [string]$d.deviceName)
            $item.Tag = [pscustomobject]@{ handle = [long]$Card.WindowHandle; deviceName = [string]$d.deviceName }
            $item.Add_Click({
                $info = $this.Tag
                Move-WindowByHandle ([long]$info.handle) ([string]$info.deviceName)
            })
            $windowContextMenu.Items.Add($item) | Out-Null
        }
    }
    $windowContextMenu.Show($ScreenPoint)
}

function Refresh-MonitorState {
    try {
        $state = Invoke-MonitorApi '/api/control/state'
        $script:CurrentState = $state
        $script:OrderedDisplays = @($state.displays | Sort-Object { [int]$_.left }, { [int]$_.top })
        $status.Text = 'MonitorLink запущен  ·  ' + $script:OrderedDisplays.Count + ' активных экран(а)'
        $activeEncoders = @($state.nativeStreams | Where-Object { $_.encoder -and $_.encodedFrames -gt 0 } | ForEach-Object { $_.encoder } | Select-Object -Unique)
        if ($activeEncoders -contains 'libx264') { $status.Text += '  ·  H.264 на ЦПУ (NVENC недоступен)' }
        elseif ($activeEncoders -contains 'h264_nvenc') { $status.Text += '  ·  H.264 / NVENC 60 FPS' }
        if ($state.usbTransport.connected -and $state.usbTransport.codec -eq 'jpeg') { $status.Text += '  ·  USB: JPEG — обновите клиент iPad' }
        $url.Text = [string]$state.url; $url.Tag = [string]$state.url; $code.Text = [string]$state.pairCode

        $virtualCount = @($script:OrderedDisplays | Where-Object { $_.isVirtual }).Count
        $displayKey = ($script:OrderedDisplays | ForEach-Object { "$($_.deviceName)|$($_.width)|$($_.height)|$($_.left)|$($_.top)|$($_.primary)|$($_.isVirtual)" }) -join ';'
        if ($displayKey -ne $script:LastDisplayKey) {
            $script:LastDisplayKey = $displayKey
            $selectedIdx = $displayList.SelectedIndex
            $displayList.BeginUpdate(); $displayList.Items.Clear()
            foreach ($d in $script:OrderedDisplays) {
                $displayList.Items.Add((Format-DisplayListLine $d)) | Out-Null
            }
            if ($selectedIdx -ge 0 -and $selectedIdx -lt $displayList.Items.Count) { $displayList.SelectedIndex = $selectedIdx }
            $displayList.EndUpdate()

            $script:SuppressPreviewSelect = $true
            try {
                $previewScreen.BeginUpdate(); $previewScreen.Items.Clear()
                foreach ($d in $script:OrderedDisplays) {
                    $kind = Format-DisplayKind $d
                    $displayItem = [pscustomobject]@{ deviceName = [string]$d.deviceName; label = ('{0} — {1}' -f $kind, $d.deviceName) }
                    $previewScreen.Items.Add($displayItem) | Out-Null
                }
                $previewScreen.EndUpdate()
                if ($previewScreen.Items.Count -gt 0) {
                    $chosen = -1
                    for ($i = 0; $i -lt $previewScreen.Items.Count; $i++) { if ($previewScreen.Items[$i].deviceName -eq $script:PreviewDeviceName) { $chosen = $i } }
                    if ($chosen -lt 0) { $chosen = 0; for ($i = 0; $i -lt $script:OrderedDisplays.Count; $i++) { if ($script:OrderedDisplays[$i].isVirtual) { $chosen = $i; break } } }
                    $previewScreen.SelectedIndex = $chosen
                    $script:PreviewDeviceName = $previewScreen.SelectedItem.deviceName
                }
            } finally {
                $script:SuppressPreviewSelect = $false
            }
            $mapPanel.Invalidate()
        }
        $addButton.Enabled = ($virtualCount -eq 0); $closeButton.Enabled = ($virtualCount -gt 0)
        $toVirtualButton.Enabled = ($virtualCount -gt 0)
        $script:LastStateRefresh = Get-Date
    } catch { $status.Text = 'MonitorLink недоступен: ' + $_.Exception.Message }
}

function Refresh-WindowList([bool]$CaptureThumbnails = $false) {
    try {
        $windows = Invoke-MonitorApi '/api/control/windows'
        $rows = @($windows | Where-Object { $_.title -notlike 'Monitor — управление экранами*' })
        $script:WindowRows = $rows

        $aliveHandles = New-Object 'System.Collections.Generic.HashSet[long]'
        foreach ($w in $rows) { [void]$aliveHandles.Add([long]$w.handle) }
        [MonitorWindowCapture]::PruneExcept($aliveHandles)

        $windowGallery.SuspendLayout()
        try {
            $staleKeys = @()
            foreach ($key in $script:WindowCards.Keys) {
                if (-not $aliveHandles.Contains([long]$key)) { $staleKeys += $key }
            }
            foreach ($key in $staleKeys) {
                $oldCard = $script:WindowCards[$key]
                $windowGallery.Controls.Remove($oldCard)
                $oldCard.Dispose()
                $script:WindowCards.Remove($key)
            }

            if ($rows.Count -eq 0) {
                if (-not $windowGallery.Controls.Contains($windowEmptyLabel)) {
                    $windowGallery.Controls.Add($windowEmptyLabel)
                }
            } else {
                if ($windowGallery.Controls.Contains($windowEmptyLabel)) {
                    $windowGallery.Controls.Remove($windowEmptyLabel)
                }
            }

            $orderedIndex = 0
            foreach ($w in $rows) {
                $handle = [long]$w.handle
                $card = $script:WindowCards[$handle]
                if ($null -eq $card) {
                    $card = New-Object WindowCardControl
                    $card.WindowHandle = $handle
                    $card.Add_MouseDown({
                        Select-WindowCard $this.WindowHandle
                        if ($_.Button -eq [System.Windows.Forms.MouseButtons]::Right) {
                            $pt = $this.PointToScreen($_.Location)
                            Open-WindowMonitorMenu $this $pt
                        }
                    })
                    $card.Add_MenuButtonClicked({
                        $pt = $this.PointToScreen((New-Object System.Drawing.Point(($this.Width - 12), ($this.Height - 10))))
                        Open-WindowMonitorMenu $this $pt
                    })
                    $card.Add_DoubleClick({
                        Select-WindowCard $this.WindowHandle
                        if ($this.IsVirtual) {
                            $target = $script:OrderedDisplays | Where-Object { $_.primary } | Select-Object -First 1
                        } else {
                            $target = $script:OrderedDisplays | Where-Object { $_.isVirtual } | Select-Object -First 1
                            if (-not $target) { $target = $script:OrderedDisplays | Where-Object { $_.primary } | Select-Object -First 1 }
                        }
                        if ($target) { Move-WindowByHandle $this.WindowHandle ([string]$target.deviceName) }
                    })
                    $script:WindowCards[$handle] = $card
                    $windowGallery.Controls.Add($card)
                }

                $where = if ($w.isVirtual) { 'iPad' } elseif ($w.deviceName) {
                    $match = $script:OrderedDisplays | Where-Object { $_.deviceName -eq $w.deviceName } | Select-Object -First 1
                    if ($match -and $match.primary) { 'основной' } elseif ($w.displayName) { [string]$w.displayName } else { [string]$w.deviceName }
                } else { 'вне экранов' }

                $card.WindowTitle = [string]$w.title
                $card.ProcessName = [string]$w.process
                $card.ExePath = [string]$w.exePath
                $card.DeviceName = [string]$w.deviceName
                $card.DisplayLabel = $where
                $card.IsVirtual = [bool]$w.isVirtual
                $card.IsMinimized = [bool]$w.minimized
                $card.IsSelected = ($handle -eq $script:SelectedWindowHandle)
                if ($null -eq $card.AppIcon -and $card.ExePath) {
                    $card.AppIcon = [MonitorWindowCapture]::GetAppIcon($card.ExePath)
                }
                if ($CaptureThumbnails) {
                    $isLive = $false
                    $thumb = [MonitorWindowCapture]::CaptureThumbnail($handle, $card.ExePath, 266, 158, [ref]$isLive)
                    $card.Thumbnail = $thumb
                }
                if ($windowGallery.Controls.GetChildIndex($card) -ne $orderedIndex) {
                    $windowGallery.Controls.SetChildIndex($card, $orderedIndex)
                }
                $card.Invalidate()
                $orderedIndex++
            }
            if ($script:SelectedWindowHandle -ne 0 -and -not $aliveHandles.Contains($script:SelectedWindowHandle)) {
                $script:SelectedWindowHandle = [long]0
            }
        } finally {
            $windowGallery.ResumeLayout()
        }
        $script:LastWindowRefresh = Get-Date
    } catch { $windowHint.Text = 'Не удалось получить список окон: ' + $_.Exception.Message }
}

function Update-Preview {
    if (-not $form.ContainsFocus -or $tabs.SelectedTab -ne $screenTab -or -not $previewEnabled.Checked -or -not $previewScreen.SelectedItem) { return }
    $device = [string]$previewScreen.SelectedItem.deviceName
    if (-not $device) { return }
    try {
        $bytes = Invoke-MonitorImage $device
        $stream = New-Object System.IO.MemoryStream(, $bytes)
        try { $image = [System.Drawing.Image]::FromStream($stream); $copy = New-Object System.Drawing.Bitmap($image); $image.Dispose() }
        finally { $stream.Dispose() }
        $old = $preview.Image
        $preview.Image = $copy
        if ($old) { $old.Dispose() }
        $previewStatus.Text = ('Кадр: {0:HH:mm:ss}  ·  только при фокусе Monitor' -f (Get-Date))
        $script:LastPreviewRefresh = Get-Date
    } catch { $previewStatus.Text = 'Предпросмотр недоступен: ' + $_.Exception.Message }
}

function Submit-MonitorAction([hashtable]$Payload) {
    try {
        $result = Invoke-MonitorApi '/api/control/display' $Payload
        $status.Text = [string]$result.message
        $script:LastDisplayKey = ''
        Refresh-MonitorState
        Refresh-WindowList -CaptureThumbnails ($tabs.SelectedTab -eq $windowTab)
    } catch {
        $message = if ($_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
        [System.Windows.Forms.MessageBox]::Show($message, 'Monitor', 'OK', 'Error') | Out-Null
    }
}

$mapPanel.Add_Paint({
    $g = $_.Graphics; $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear($mapPanel.BackColor); $script:MapHits = @()
    $items = @($script:OrderedDisplays)
    if ($items.Count -eq 0) { return }
    $minX = [double](($items | Measure-Object left -Minimum).Minimum); $minY = [double](($items | Measure-Object top -Minimum).Minimum)
    $maxX = [double](($items | ForEach-Object { [int]$_.left + [int]$_.width } | Measure-Object -Maximum).Maximum)
    $maxY = [double](($items | ForEach-Object { [int]$_.top + [int]$_.height } | Measure-Object -Maximum).Maximum)
    $areaW = [Math]::Max(1, $maxX - $minX); $areaH = [Math]::Max(1, $maxY - $minY)
    $plot = New-Object System.Drawing.RectangleF(16, 38, [Math]::Max(1, $mapPanel.ClientSize.Width - 32), [Math]::Max(1, $mapPanel.ClientSize.Height - 52))
    $scale = [Math]::Min($plot.Width / $areaW, $plot.Height / $areaH)
    $offsetX = $plot.Left + ($plot.Width - $areaW * $scale) / 2; $offsetY = $plot.Top + ($plot.Height - $areaH * $scale) / 2
    foreach ($d in $items) {
        $r = New-Object System.Drawing.RectangleF(($offsetX + ([double]$d.left - $minX) * $scale), ($offsetY + ([double]$d.top - $minY) * $scale), ([double]$d.width * $scale), ([double]$d.height * $scale))
        $fill = if ($d.isVirtual) { [System.Drawing.Color]::FromArgb(31, 112, 139) } elseif ($d.primary) { [System.Drawing.Color]::FromArgb(49, 60, 75) } else { [System.Drawing.Color]::FromArgb(37, 46, 58) }
        $brush = New-Object System.Drawing.SolidBrush($fill); $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(82, 199, 243), 2)
        $g.FillRectangle($brush, $r); $g.DrawRectangle($pen, $r.X, $r.Y, $r.Width, $r.Height)
        $label = if ($d.isVirtual) { "iPad`n$($d.width)×$($d.height)" } elseif ($d.primary) { "ОСНОВНОЙ`n$($d.width)×$($d.height)" } else { "МОНИТОР`n$($d.width)×$($d.height)" }
        $font = New-Object System.Drawing.Font('Segoe UI Semibold', 8.5)
        $sf = New-Object System.Drawing.StringFormat; $sf.Alignment = 'Center'; $sf.LineAlignment = 'Center'
        $g.DrawString($label, $font, [System.Drawing.Brushes]::White, $r, $sf)
        $script:MapHits += [pscustomobject]@{ display = $d; rect = $r }
        $brush.Dispose(); $pen.Dispose(); $font.Dispose(); $sf.Dispose()
    }
})
$mapPanel.Add_MouseClick({
    foreach ($hit in $script:MapHits) {
        if ($hit.rect.Contains([single]$_.X, [single]$_.Y)) {
            for ($i = 0; $i -lt $previewScreen.Items.Count; $i++) {
                if ($previewScreen.Items[$i].deviceName -eq $hit.display.deviceName) { $previewScreen.SelectedIndex = $i; break }
            }
            break
        }
    }
})

$tabs.Add_SelectedIndexChanged({
    if ($tabs.SelectedTab -eq $windowTab) {
        Refresh-WindowList -CaptureThumbnails $true
    } else {
        Update-Preview
    }
})

$refreshState.Add_Click({ $script:LastDisplayKey = ''; Refresh-MonitorState })
$copyCode.Add_Click({ if ($code.Text -match '^\d{6}$') { [System.Windows.Forms.Clipboard]::SetText($code.Text); $status.Text = 'Код скопирован' } })
$url.Add_LinkClicked({ if ($url.Tag) { Start-Process ([string]$url.Tag) } })
$leftButton.Add_Click({ Submit-MonitorAction @{ action = 'position'; side = 'left' } })
$rightButton.Add_Click({ Submit-MonitorAction @{ action = 'position'; side = 'right' } })
$moveLeftButton.Add_Click({
    $i = $displayList.SelectedIndex
    if ($i -gt 0 -and $i -lt $script:OrderedDisplays.Count) {
        $tmp = $script:OrderedDisplays[$i - 1]; $script:OrderedDisplays[$i - 1] = $script:OrderedDisplays[$i]; $script:OrderedDisplays[$i] = $tmp
        $displayList.BeginUpdate(); $displayList.Items.Clear()
        foreach ($d in $script:OrderedDisplays) { $displayList.Items.Add((Format-DisplayListLine $d)) | Out-Null }
        $displayList.SelectedIndex = $i - 1
        $displayList.EndUpdate(); $mapPanel.Invalidate()
    }
})
$moveRightButton.Add_Click({
    $i = $displayList.SelectedIndex
    if ($i -ge 0 -and $i -lt $script:OrderedDisplays.Count - 1) {
        $tmp = $script:OrderedDisplays[$i + 1]; $script:OrderedDisplays[$i + 1] = $script:OrderedDisplays[$i]; $script:OrderedDisplays[$i] = $tmp
        $displayList.BeginUpdate(); $displayList.Items.Clear()
        foreach ($d in $script:OrderedDisplays) { $displayList.Items.Add((Format-DisplayListLine $d)) | Out-Null }
        $displayList.SelectedIndex = $i + 1
        $displayList.EndUpdate(); $mapPanel.Invalidate()
    }
})
$applyOrderButton.Add_Click({ if ($script:OrderedDisplays.Count -gt 0) { Submit-MonitorAction @{ action = 'order'; deviceNames = @($script:OrderedDisplays | ForEach-Object { [string]$_.deviceName }) } } })
$addButton.Add_Click({ Submit-MonitorAction @{ action = 'add' } })
$closeButton.Add_Click({
    if ([System.Windows.Forms.MessageBox]::Show('Перед отключением окна с iPad будут перемещены на основной экран. Продолжить?', 'Закрыть виртуальный экран', 'YesNo', 'Question') -eq 'Yes') { Submit-MonitorAction @{ action = 'close' } }
})
$settingsButton.Add_Click({ Start-Process 'ms-settings:display' })
$openButton.Add_Click({ if ($url.Tag) { Start-Process ([string]$url.Tag) } else { Refresh-MonitorState } })
$previewScreen.Add_SelectedIndexChanged({
    if (-not $script:SuppressPreviewSelect -and $previewScreen.SelectedItem) {
        $script:PreviewDeviceName = [string]$previewScreen.SelectedItem.deviceName
        Update-Preview
    }
})
$previewEnabled.Add_CheckedChanged({ if ($previewEnabled.Checked) { Update-Preview } else { $previewStatus.Text = 'Предпросмотр приостановлен' } })
$refreshWindows.Add_Click({ Refresh-WindowList -CaptureThumbnails $true })
$toVirtualButton.Add_Click({
    $target = $script:OrderedDisplays | Where-Object { $_.isVirtual } | Select-Object -First 1
    if ($target) { Move-WindowByHandle $script:SelectedWindowHandle ([string]$target.deviceName) }
})
$toPrimaryButton.Add_Click({
    $target = $script:OrderedDisplays | Where-Object { $_.primary } | Select-Object -First 1
    if ($target) { Move-WindowByHandle $script:SelectedWindowHandle ([string]$target.deviceName) }
})
function Submit-WindowBatch([string]$Action) {
    try {
        $result = Invoke-MonitorApi '/api/control/window' @{ action = $Action }
        $status.Text = [string]$result.message
        Refresh-WindowList -CaptureThumbnails ($tabs.SelectedTab -eq $windowTab)
    } catch {
        $message = if ($_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
        [System.Windows.Forms.MessageBox]::Show($message, 'Перемещение окон', 'OK', 'Error') | Out-Null
    }
}
$rescueButton.Add_Click({ Submit-WindowBatch 'restore' })
$moveAllButton.Add_Click({ Submit-WindowBatch 'move_all_to_primary' })

try { Ensure-MonitorLink } catch { $status.Text = $_.Exception.Message }
$timer = New-Object System.Windows.Forms.Timer; $timer.Interval = 1500
$timer.Add_Tick({
    if (((Get-Date) - $script:LastStateRefresh).TotalSeconds -gt 10) { Refresh-MonitorState }
    if ($form.ContainsFocus) {
        if ($tabs.SelectedTab -eq $windowTab) {
            if (((Get-Date) - $script:LastWindowRefresh).TotalSeconds -gt 2.5) { Refresh-WindowList -CaptureThumbnails $true }
        } elseif ($previewEnabled.Checked -and ((Get-Date) - $script:LastPreviewRefresh).TotalSeconds -gt 1.5) {
            Update-Preview
        }
    }
})
$timer.Start()
$form.Add_Shown({
    Refresh-MonitorState
    Refresh-WindowList -CaptureThumbnails ($tabs.SelectedTab -eq $windowTab)
})
$form.Add_FormClosed({
    $timer.Stop()
    if ($preview.Image) { $preview.Image.Dispose() }
    [MonitorWindowCapture]::ClearAll()
    $PanelMutex.ReleaseMutex()
    $PanelMutex.Dispose()
})
$form.ShowInTaskbar = $true; $form.Visible = $true
[System.Windows.Forms.Application]::Run($form)
