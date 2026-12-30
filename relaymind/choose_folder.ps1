# Shows the folder window of Windows and prints the chosen folder. Prints nothing if the person closes it.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms

$documents = [Environment]::GetFolderPath('MyDocuments')
$start = Join-Path $documents 'GitHub'
if (-not (Test-Path -LiteralPath $start)) { $start = $documents }

# Without an owner in front, the window can open behind the browser.
$owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true; ShowInTaskbar = $false }

# .NET Framework only offers the old folder tree. This is the window that Explorer and other programs use.
$code = @'
using System;
using System.Runtime.InteropServices;

public static class FolderWindow {
    [ComImport, Guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7")]
    class FileOpenDialog { }

    // Windows finds these methods by their order, so the unused ones must stay.
    [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IFileDialog {
        [PreserveSig] int Show(IntPtr owner);
        void SetFileTypes(); void SetFileTypeIndex(); void GetFileTypeIndex(); void Advise(); void Unadvise();
        void SetOptions(uint options);
        void GetOptions(out uint options);
        void SetDefaultFolder(IShellItem folder);
        void SetFolder(); void GetFolder(); void GetCurrentSelection(); void SetFileName(); void GetFileName();
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
        void SetOkButtonLabel(); void SetFileNameLabel();
        void GetResult(out IShellItem item);
    }

    [ComImport, Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellItem {
        void BindToHandler(); void GetParent();
        void GetDisplayName(uint form, [MarshalAs(UnmanagedType.LPWStr)] out string name);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void SHCreateItemFromParsingName(string path, IntPtr context, ref Guid type, out IShellItem item);

    public static string Choose(IntPtr owner, string title, string start) {
        IFileDialog dialog = (IFileDialog)new FileOpenDialog();
        uint options;
        dialog.GetOptions(out options);
        dialog.SetOptions(options | 0x20 | 0x40);  // Folders only, and only those with a real path.
        dialog.SetTitle(title);
        Guid type = typeof(IShellItem).GUID;
        IShellItem item;
        SHCreateItemFromParsingName(start, IntPtr.Zero, ref type, out item);
        dialog.SetDefaultFolder(item);  // Windows itself remembers the last place and prefers it.
        int result = dialog.Show(owner);
        if (result == unchecked((int)0x800704C7)) return "";  // Closed without a choice.
        Marshal.ThrowExceptionForHR(result);
        dialog.GetResult(out item);
        string path;
        item.GetDisplayName(0x80058000, out path);
        return path;
    }
}
'@
$title = 'Choose a project folder for Octopus Relay'
try {
    Add-Type -TypeDefinition $code
    $chosen = [FolderWindow]::Choose($owner.Handle, $title, $start)
} catch {
    # The old folder tree works everywhere.
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog -Property @{ Description = $title; SelectedPath = $start }
    $chosen = if ($dialog.ShowDialog($owner) -eq 'OK') { $dialog.SelectedPath } else { '' }
}
# Bytes, because the text output of Windows depends on its language.
$bytes = [Text.Encoding]::UTF8.GetBytes($chosen)
$output = [Console]::OpenStandardOutput()
$output.Write($bytes, 0, $bytes.Length)
$output.Flush()
