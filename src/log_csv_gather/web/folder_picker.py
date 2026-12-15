"""윈도우 탐색기 형식의 폴더 선택 창.

웹 화면은 이 PC(127.0.0.1)에서만 열리므로, 서버가 직접 윈도우 폴더 선택 창을 띄우고 고른 경로를 돌려준다.
포터블 Python에는 tkinter가 없어, 윈도우 기본 구성인 PowerShell로 IFileOpenDialog(폴더 선택 모드)를 띄운다.
윈도우가 아니거나 창을 띄울 수 없으면 None 대신 FolderPickerUnavailable을 올려, 화면이 웹 폴더 탐색기로 대신하게 한다.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading

PICK_TIMEOUT_SECONDS = 15 * 60
_PICK_LOCK = threading.Lock()


class FolderPickerUnavailable(RuntimeError):
    pass


class FolderPickerBusy(RuntimeError):
    pass


_SCRIPT = r'''
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class LcgFolderPicker {
    [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")] class FileOpenDialogRCW {}
    [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IFileDialog {
        [PreserveSig] int Show(IntPtr parent);
        void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
        void SetFileTypeIndex(uint iFileType);
        void GetFileTypeIndex(out uint piFileType);
        void Advise(IntPtr pfde, out uint pdwCookie);
        void Unadvise(uint dwCookie);
        void SetOptions(uint fos);
        void GetOptions(out uint pfos);
        void SetDefaultFolder(IShellItem psi);
        void SetFolder(IShellItem psi);
        void GetFolder(out IShellItem ppsi);
        void GetCurrentSelection(out IShellItem ppsi);
        void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
        void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
        void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
        void GetResult(out IShellItem ppsi);
    }
    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellItem {
        void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
        void GetParent(out IShellItem ppsi);
        void GetDisplayName(uint sigdnName, [MarshalAs(UnmanagedType.LPWStr)] out string ppszName);
    }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void SHCreateItemFromParsingName(string pszPath, IntPtr pbc, ref Guid riid, out IShellItem ppv);

    public static string Pick(string title, string initial, IntPtr owner) {
        IFileDialog dialog = (IFileDialog)new FileOpenDialogRCW();
        uint options;
        dialog.GetOptions(out options);
        dialog.SetOptions(options | 0x20u | 0x40u);  // FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM
        if (!String.IsNullOrEmpty(title)) dialog.SetTitle(title);
        dialog.SetOkButtonLabel("폴더 선택");
        if (!String.IsNullOrEmpty(initial) && System.IO.Directory.Exists(initial)) {
            try {
                Guid iid = typeof(IShellItem).GUID;
                IShellItem folder;
                SHCreateItemFromParsingName(initial, IntPtr.Zero, ref iid, out folder);
                dialog.SetFolder(folder);
            } catch (Exception) { }
        }
        if (dialog.Show(owner) != 0) return null;  // 취소
        IShellItem result;
        dialog.GetResult(out result);
        string path;
        result.GetDisplayName(0x80058000u, out path);  // SIGDN_FILESYSPATH
        return path;
    }
}
"@
# 브라우저 뒤에 숨지 않도록, 화면에 보이지 않는 맨 위 창을 주인으로 삼는다.
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = "None"
$owner.Opacity = 0
$owner.StartPosition = "CenterScreen"
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Show()
$owner.Activate()
try {
    $picked = [LcgFolderPicker]::Pick($env:LCG_PICK_TITLE, $env:LCG_PICK_INITIAL, $owner.Handle)
} finally {
    $owner.Close()
}
if ($picked) { [Console]::Out.Write("PICKED:" + $picked) } else { [Console]::Out.Write("CANCELLED") }
'''


def pick_folder(title: str = "폴더 선택", initial: str | None = None) -> str | None:
    """폴더 선택 창을 띄우고 고른 경로를 돌려준다. 취소하면 None."""
    if sys.platform != "win32":
        raise FolderPickerUnavailable("윈도우에서만 폴더 선택 창을 띄울 수 있습니다.")
    if not _PICK_LOCK.acquire(blocking=False):
        raise FolderPickerBusy("폴더 선택 창이 이미 열려 있습니다.")
    try:
        encoded = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
        env = {**os.environ, "LCG_PICK_TITLE": title, "LCG_PICK_INITIAL": initial or ""}
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                capture_output=True,
                env=env,
                timeout=PICK_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FolderPickerUnavailable(f"폴더 선택 창을 띄우지 못했습니다: {exc}") from exc
        output = completed.stdout.decode("utf-8", errors="replace").strip().lstrip("\ufeff")
        if output.startswith("PICKED:"):
            return output[len("PICKED:"):]
        if output == "CANCELLED":
            return None
        detail = completed.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise FolderPickerUnavailable("폴더 선택 창을 띄우지 못했습니다" + (f": {detail[-1]}" if detail else "."))
    finally:
        _PICK_LOCK.release()
