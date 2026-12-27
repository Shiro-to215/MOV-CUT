Option Explicit

Dim fso, shell, appDir, pythonw, cmd, pyRoot, folder, subFolder, bestName, cand

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = appDir

pythonw = ""

' 1. Local virtualenv inside repository
If fso.FileExists(appDir & "\.venv\Scripts\pythonw.exe") Then
    pythonw = appDir & "\.venv\Scripts\pythonw.exe"
ElseIf fso.FileExists(appDir & "\venv\Scripts\pythonw.exe") Then
    pythonw = appDir & "\venv\Scripts\pythonw.exe"
End If

' 2. Per-user Python 3.x installs (prefer highest version name)
If pythonw = "" Then
    pyRoot = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python"
    If fso.FolderExists(pyRoot) Then
        Set folder = fso.GetFolder(pyRoot)
        bestName = ""
        For Each subFolder In folder.SubFolders
            If LCase(Left(subFolder.Name, 7)) = "python3" Then
                cand = subFolder.Path & "\pythonw.exe"
                If fso.FileExists(cand) Then
                    If StrComp(subFolder.Name, bestName, vbTextCompare) > 0 Then
                        bestName = subFolder.Name
                        pythonw = cand
                    End If
                End If
            End If
        Next
    End If
End If

' 3. Fallback to pythonw on PATH
If pythonw <> "" Then
    cmd = """" & pythonw & """ """ & appDir & "\run.py"""
Else
    cmd = "pythonw """ & appDir & "\run.py"""
End If

shell.Run cmd, 1, False
