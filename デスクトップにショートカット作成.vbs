Option Explicit

Dim fso, shell, appDir, vbsPath, icoPath, targetDir, lnkPath, sc, wscriptPath, silentMode, msg

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
vbsPath = appDir & "\MOV-CUT.vbs"
icoPath = appDir & "\assets\mov-cut.ico"
wscriptPath = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")

If Not fso.FileExists(vbsPath) Then
    MsgBox "MOV-CUT.vbs not found: " & vbsPath, vbCritical, "MOV-CUT"
    WScript.Quit 1
End If

silentMode = False
If WScript.Arguments.Count >= 1 Then
    targetDir = WScript.Arguments(0)
    silentMode = True
Else
    targetDir = shell.SpecialFolders("Desktop")
End If

lnkPath = targetDir & "\MOV-CUT.lnk"
Set sc = shell.CreateShortcut(lnkPath)
sc.TargetPath = wscriptPath
sc.Arguments = """" & vbsPath & """"
sc.WorkingDirectory = appDir
sc.Description = "MOV-CUT"
If fso.FileExists(icoPath) Then
    sc.IconLocation = icoPath & ",0"
End If
sc.Save

If Not silentMode Then
    msg = ChrW(&H30C7) & ChrW(&H30B9) & ChrW(&H30AF) & ChrW(&H30C8) & ChrW(&H30C3) & ChrW(&H30D7) & _
          ChrW(&H306B) & " MOV-CUT " & _
          ChrW(&H306E) & ChrW(&H30B7) & ChrW(&H30E7) & ChrW(&H30FC) & ChrW(&H30C8) & ChrW(&H30AB) & ChrW(&H30C3) & ChrW(&H30C8) & _
          ChrW(&H3092) & ChrW(&H4F5C) & ChrW(&H6210) & ChrW(&H3057) & ChrW(&H307E) & ChrW(&H3057) & ChrW(&H305F) & ChrW(&H3002)
    MsgBox msg, vbInformation, "MOV-CUT"
End If
