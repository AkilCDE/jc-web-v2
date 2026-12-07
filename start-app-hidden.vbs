Set objFSO = CreateObject("Scripting.FileSystemObject")
strPath = objFSO.GetParentFolderName(WScript.ScriptFullName)

If objFSO.FileExists(strPath & "\.venv\Scripts\python.exe") Then
    strPython = ".venv\Scripts\python.exe"
Else
    strPython = "webv2\Scripts\python.exe"
End If

Set objShell = CreateObject("WScript.Shell")
objShell.Run "cmd /c cd /d """ & strPath & """ && " & strPython & " -m waitress --host 0.0.0.0 --port 5000 wsgi:app", 0, False