Option Explicit

Dim fso, shell, appDir, pythonw, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = appDir

pythonw = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python314\pythonw.exe"
If fso.FileExists(pythonw) Then
    cmd = """" & pythonw & """ """ & appDir & "\run.py"""
Else
    cmd = "pythonw """ & appDir & "\run.py"""
End If

shell.Run cmd, 1, False
