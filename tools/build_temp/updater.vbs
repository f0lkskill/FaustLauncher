Option Explicit
On Error Resume Next

Dim fso, WshShell
Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")

' Paths and arguments
Dim scriptFull, scriptName, currentDir, sourceDir, rootDir, stageBase
Dim stageRoot, bakRoot, logPath, resultFile, versionTag
Dim modeNew, isElevated, pidNum, selfPid, currentStageName

' State
Dim allowCleanupBak, rollbackOk, internalSwapped
Dim topFiles(), topCount, committedCount
Dim mergedRels(), mergedHasBak(), mergedCount
Dim retryCount, lastErrNumber, lastErrDesc

retryCount = 40
allowCleanupBak = True
rollbackOk = True
internalSwapped = False
topCount = 0
committedCount = 0
mergedCount = 0
selfPid = 0
currentStageName = "init"
lastErrNumber = 0
lastErrDesc = ""
ReDim topFiles(0)
ReDim mergedRels(0)
ReDim mergedHasBak(0)

scriptFull = WScript.ScriptFullName
scriptName = WScript.ScriptName
currentDir = fso.GetParentFolderName(scriptFull)

ParseArgs

If Not modeNew Then
    InitLegacyLayout
End If
If rootDir = "" Or stageBase = "" Or sourceDir = "" Then
    QuitClean 1
End If
If fso.FolderExists(rootDir) Then
    Err.Clear
    WshShell.CurrentDirectory = rootDir
End If

' Transactional work dirs (stage/backup) must live on the same volume as the
' install root: FileSystemObject.MoveFolder cannot move folders across drives
' (error 70 "Permission denied"), which broke commit when downloads/extraction
' were staged under LOCALAPPDATA (C:) while the launcher was installed on
' another volume (e.g. D:). Keep the archive/extract cache in stageBase and
' place only these work dirs next to the install root when needed.
Dim workBase
If IsSameVolume(stageBase, rootDir) Then
    workBase = stageBase
Else
    workBase = fso.BuildPath(rootDir, "cache")
End If
stageRoot = fso.BuildPath(workBase, "update_tmp")
bakRoot = fso.BuildPath(workBase, "update_bak")
If logPath = "" Then logPath = fso.BuildPath(stageBase, "updater.log")
If resultFile = "" Then resultFile = fso.BuildPath(stageBase, "updater_result.txt")

EnsureFolderPath stageBase
EnsureFolderPath fso.GetParentFolderName(logPath)
EnsureFolderPath fso.GetParentFolderName(resultFile)

LogLine "==== updater start mode=" & IIfText(modeNew, "new", "legacy") & " version=" & versionTag & " pid=" & CStr(pidNum) & " elevated=" & CStr(isElevated) & " ===="
WriteResult "running", "init", ""

currentStage "validate"
If Not ValidateLayout() Then
    AbortUpdate "invalid update layout (root/source package incomplete)", True, "validate"
End If

MigrateLegacyDirs

currentStage "wait"
If Not WaitForLauncherExit(30000) Then
    AbortUpdate "wait for launcher exit timed out", False, "wait"
End If

' Recover an interrupted previous commit.
If Not fso.FolderExists(fso.BuildPath(rootDir, "_internal")) And _
   fso.FolderExists(fso.BuildPath(bakRoot, "_internal")) Then
    If MoveFolderRetry(fso.BuildPath(bakRoot, "_internal"), fso.BuildPath(rootDir, "_internal"), 40) Then
        LogLine "recovered _internal from previous backup"
    End If
End If
If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 20
If fso.FolderExists(bakRoot) Then
    If fso.FolderExists(fso.BuildPath(rootDir, "_internal")) Then
        MergeUserSkins fso.BuildPath(bakRoot, "_internal"), fso.BuildPath(rootDir, "_internal")
    End If
    DeleteFolderRetry bakRoot, 20
End If

' ========== 1) Stage new files on the install volume ==========
currentStage "stage"
If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 20
If Not EnsureFolderPath(stageRoot) Then
    AbortUpdate "cannot create stage dir: " & stageRoot, True, "stage"
End If

Dim file, fd, stagedInternal, okCopy
topCount = 0
ReDim topFiles(0)
For Each file In fso.GetFolder(sourceDir).Files
    If LCase(file.Name) <> "updater.vbs" Then
        If Not CopyFileRetry(file.Path, fso.BuildPath(stageRoot, file.Name), True, retryCount) Then
            AbortUpdate "stage top file failed: " & file.Name & " (" & lastErrDesc & ")", True, "stage"
        End If
        ReDim Preserve topFiles(topCount)
        topFiles(topCount) = file.Name
        topCount = topCount + 1
    End If
Next
If topCount = 0 Then
    AbortUpdate "source package has no top-level files", True, "stage"
End If

For Each fd In fso.GetFolder(sourceDir).SubFolders
    If LCase(fd.Name) <> "_internal" Then
        If Not CopyFolderRetry(fd.Path, fso.BuildPath(stageRoot, fd.Name), True, retryCount) Then
            AbortUpdate "stage subdir failed: " & fd.Name & " (" & lastErrDesc & ")", True, "stage"
        End If
    End If
Next

stagedInternal = fso.BuildPath(stageRoot, "_internal")
If fso.FolderExists(fso.BuildPath(sourceDir, "_internal")) Then
    If Not CopyFolderRetry(fso.BuildPath(sourceDir, "_internal"), stagedInternal, True, retryCount) Then
        AbortUpdate "stage _internal failed (" & lastErrDesc & ")", True, "stage"
    End If
End If

' ========== 2) Transactional commit ==========
currentStage "commit"
If fso.FolderExists(bakRoot) Then DeleteFolderRetry bakRoot, 20
If Not EnsureFolderPath(bakRoot) Then
    AbortUpdate "cannot create backup dir: " & bakRoot, True, "commit"
End If

Dim commitError, mainInternal, stagedTop, dest, backup, name
commitError = ""
mainInternal = fso.BuildPath(rootDir, "_internal")

If fso.FolderExists(stagedInternal) Then
    If fso.FolderExists(mainInternal) Then
        If Not MoveFolderRetry(mainInternal, fso.BuildPath(bakRoot, "_internal"), 80) Then
            commitError = "backup _internal failed: " & lastErrDesc
        End If
    End If
    If commitError = "" Then
        If MoveFolderRetry(stagedInternal, mainInternal, 80) Then
            internalSwapped = True
        Else
            commitError = "replace _internal failed: " & lastErrDesc
        End If
    End If
End If

If commitError = "" Then
    Dim ti
    For ti = 0 To topCount - 1
        name = topFiles(ti)
        dest = fso.BuildPath(rootDir, name)
        backup = fso.BuildPath(bakRoot, name)
        stagedTop = fso.BuildPath(stageRoot, name)
        If fso.FileExists(dest) Then
            If Not MoveFileRetry(dest, backup, 80) Then
                commitError = "backup top file failed: " & name & " (" & lastErrDesc & ")"
                Exit For
            End If
        End If
        If Not MoveFileRetry(stagedTop, dest, 80) Then
            commitError = "replace top file failed: " & name & " (" & lastErrDesc & ")"
            Exit For
        End If
        committedCount = committedCount + 1
    Next
End If

' Merge staged subdirectories file-by-file, keeping old files in backup for rollback.
If commitError = "" Then
    Dim subFd
    For Each subFd In fso.GetFolder(stageRoot).SubFolders
        If LCase(subFd.Name) <> "_internal" Then
            If Not CommitFolderTree(subFd.Path, subFd.Name) Then
                commitError = "merge subdir failed: " & subFd.Name & " (" & lastErrDesc & ")"
                Exit For
            End If
        End If
    Next
End If

If commitError = "" And Not VerifyInstalled() Then
    commitError = "installed files verification failed"
End If

If commitError <> "" Then
    LogLine "commit failed: " & commitError
    RollbackCommit
    If rollbackOk Then
        LogLine "rollback completed, old version restored"
        AbortUpdate commitError, True, "commit"
    Else
        allowCleanupBak = False
        LogLine "rollback incomplete, backup kept at " & bakRoot
        AbortUpdate commitError, True, "commit"
    End If
End If

' ========== 3) Preserve user skins from old _internal ==========
Dim skinsOk
skinsOk = True
If fso.FolderExists(fso.BuildPath(bakRoot, "_internal")) And _
   fso.FolderExists(mainInternal) Then
    skinsOk = MergeUserSkins(fso.BuildPath(bakRoot, "_internal"), mainInternal)
End If
If Not skinsOk Then
    allowCleanupBak = False
    LogLine "user skin migration failed, backup kept at " & bakRoot
Else
    If fso.FolderExists(bakRoot) Then
        If Not DeleteFolderRetry(bakRoot, 40) Then
            LogLine "backup cleanup failed (will be removed next update): " & bakRoot
        End If
    End If
End If

' ========== 4) Cleanup and relaunch ==========
If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 20
If Not modeNew Then CleanupSource
If modeNew Then CleanupNewSource
WriteResult "success", "done", ""
LogLine "update success, launching " & fso.BuildPath(rootDir, "FaustLauncher.exe")
NormalizeInstallAcl rootDir
LaunchLauncher
QuitClean 0

' ==================== Procedures ====================

Sub ParseArgs()
    On Error Resume Next
    Dim i, arg, val
    modeNew = False
    isElevated = False
    pidNum = 0
    rootDir = ""
    stageBase = ""
    sourceDir = ""
    versionTag = ""
    resultFile = ""
    logPath = ""
    For i = 0 To WScript.Arguments.Count - 1
        arg = LCase(Trim(CStr(WScript.Arguments(i))))
        If i + 1 <= WScript.Arguments.Count - 1 Then
            val = CStr(WScript.Arguments(i + 1))
        Else
            val = ""
        End If
        If arg = "--root" Then
            rootDir = val
        ElseIf arg = "--stage" Then
            stageBase = val
        ElseIf arg = "--source" Then
            sourceDir = val
        ElseIf arg = "--version" Then
            versionTag = val
        ElseIf arg = "--pid" Then
            If IsNumeric(Trim(val)) Then pidNum = CLng(Trim(val))
        ElseIf arg = "--mode" Then
            isElevated = (LCase(Trim(val)) = "elevated")
        ElseIf arg = "--result" Then
            resultFile = val
        ElseIf arg = "--log" Then
            logPath = val
        End If
    Next
    If rootDir <> "" And stageBase <> "" Then
        modeNew = True
    End If
    If sourceDir = "" Then sourceDir = currentDir
End Sub

Sub InitLegacyLayout()
    On Error Resume Next
    Dim up1Dir, up2Dir, arg0, arg1
    modeNew = False
    sourceDir = currentDir
    up1Dir = fso.GetParentFolderName(currentDir)
    up2Dir = fso.GetParentFolderName(up1Dir)
    rootDir = fso.GetParentFolderName(up2Dir)
    If LCase(fso.GetFileName(up1Dir)) <> "new_version" Or _
       LCase(fso.GetFileName(up2Dir)) <> "cache" Then
        QuitClean 1
    End If
    stageBase = fso.BuildPath(rootDir, "cache")
    logPath = fso.BuildPath(stageBase, "updater.log")
    resultFile = fso.BuildPath(stageBase, "updater_result.txt")
    versionTag = ""
    If WScript.Arguments.Count > 0 Then
        arg0 = Trim(CStr(WScript.Arguments(0)))
        If IsNumeric(arg0) Then pidNum = CLng(arg0)
    End If
    If WScript.Arguments.Count > 1 Then
        arg1 = LCase(Trim(CStr(WScript.Arguments(1))))
        If arg1 = "elevated" Then isElevated = True
    End If
End Sub

Sub MigrateLegacyDirs()
    On Error Resume Next
    Dim legacyStage, legacyBak
    legacyStage = fso.BuildPath(rootDir, "_update_tmp")
    legacyBak = fso.BuildPath(rootDir, "_update_bak")
    If fso.FolderExists(legacyBak) Then
        If Not fso.FolderExists(bakRoot) Then
            MoveFolderRetry legacyBak, bakRoot, 10
        Else
            DeleteFolderRetry legacyBak, 10
        End If
    End If
    If fso.FolderExists(legacyStage) Then DeleteFolderRetry legacyStage, 10
End Sub

Function ValidateLayout()
    On Error Resume Next
    ValidateLayout = False
    If Not fso.FolderExists(rootDir) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(rootDir, "FaustLauncher.exe")) Then Exit Function
    If Not fso.FolderExists(fso.BuildPath(rootDir, "_internal")) And _
       Not fso.FolderExists(fso.BuildPath(rootDir, "web")) Then Exit Function
    If Not fso.FolderExists(sourceDir) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(sourceDir, "FaustLauncher.exe")) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(sourceDir, "_internal\web\app\index.html")) And _
       Not fso.FileExists(fso.BuildPath(sourceDir, "web\app\index.html")) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(sourceDir, "updater.vbs")) Then Exit Function
    ValidateLayout = True
End Function

Function VerifyInstalled()
    On Error Resume Next
    VerifyInstalled = False
    If Not fso.FileExists(fso.BuildPath(rootDir, "FaustLauncher.exe")) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(rootDir, "config\settings.json")) Then Exit Function
    If Not fso.FileExists(fso.BuildPath(rootDir, "_internal\web\app\index.html")) And _
       Not fso.FileExists(fso.BuildPath(rootDir, "web\app\index.html")) Then Exit Function
    VerifyInstalled = True
End Function

Function IIfText(cond, a, b)
    If cond Then
        IIfText = a
    Else
        IIfText = b
    End If
End Function

Sub currentStage(stageName)
    On Error Resume Next
    currentStageName = CStr(stageName)
    WriteResult "running", currentStageName, ""
End Sub

Sub QuitClean(code)
    On Error Resume Next
    Set fso = Nothing
    Set WshShell = Nothing
    WScript.Quit code
End Sub

Sub EnsureFolderPathSub(folderPath)
    EnsureFolderPath folderPath
End Sub

Function EnsureFolderPath(folderPath)
    On Error Resume Next
    Dim parent
    EnsureFolderPath = False
    If folderPath = "" Then Exit Function
    If fso.FolderExists(folderPath) Then
        EnsureFolderPath = True
        Exit Function
    End If
    parent = fso.GetParentFolderName(folderPath)
    If parent <> "" And Not fso.FolderExists(parent) Then
        EnsureFolderPath parent
    End If
    Err.Clear
    fso.CreateFolder folderPath
    EnsureFolderPath = fso.FolderExists(folderPath)
End Function

Function SafeStr(text)
    On Error Resume Next
    SafeStr = ""
    If IsNull(text) Or IsEmpty(text) Then Exit Function
    SafeStr = CStr(text)
End Function

Function SafeValue(text)
    On Error Resume Next
    Dim value
    value = SafeStr(text)
    value = Replace(value, vbCr, " ")
    value = Replace(value, vbLf, " ")
    SafeValue = value
End Function

Sub WriteResult(status, stageName, errMsg)
    On Error Resume Next
    Dim folder, stream
    If resultFile = "" Then Exit Sub
    folder = fso.GetParentFolderName(resultFile)
    If folder <> "" And Not fso.FolderExists(folder) Then EnsureFolderPath folder
    Err.Clear
    Set stream = fso.CreateTextFile(resultFile, True, True)
    If Err.Number <> 0 Or stream Is Nothing Then Exit Sub
    stream.WriteLine "version=" & SafeValue(versionTag)
    stream.WriteLine "status=" & SafeValue(status)
    stream.WriteLine "stage=" & SafeValue(stageName)
    stream.WriteLine "error=" & SafeValue(errMsg)
    stream.WriteLine "time=" & SafeValue(CStr(Now))
    stream.Close
End Sub

Sub LogLine(msg)
    On Error Resume Next
    Dim folder, stream
    If logPath = "" Then Exit Sub
    folder = fso.GetParentFolderName(logPath)
    If folder <> "" And Not fso.FolderExists(folder) Then EnsureFolderPath folder
    Err.Clear
    Set stream = fso.OpenTextFile(logPath, 8, True, -1)
    If Err.Number = 0 And Not (stream Is Nothing) Then
        stream.WriteLine Now & "  " & msg
        stream.Close
    End If
End Sub

Sub AbortUpdate(msg, relaunch, stageName)
    On Error Resume Next
    LogLine "UPDATE FAILED [" & stageName & "]: " & msg
    WriteResult "failed", stageName, msg
    If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 20
    If allowCleanupBak Then
        If fso.FolderExists(bakRoot) Then DeleteFolderRetry bakRoot, 20
    End If
    If relaunch And fso.FileExists(fso.BuildPath(rootDir, "FaustLauncher.exe")) Then
        LaunchLauncher
    End If
    QuitClean 1
End Sub

Sub LaunchLauncher()
    On Error Resume Next
    Dim exe
    exe = fso.BuildPath(rootDir, "FaustLauncher.exe")
    If Not fso.FileExists(exe) Then
        LogLine "FaustLauncher.exe not found for relaunch"
        Exit Sub
    End If
    Err.Clear
    WshShell.CurrentDirectory = rootDir
    If isElevated Then
        WshShell.Run "explorer.exe """ & exe & """", 1, False
    Else
        WshShell.Run """" & exe & """", 1, False
    End If
    If Err.Number <> 0 Then
        Err.Clear
        WshShell.Run """" & exe & """", 1, False
    End If
    If Err.Number <> 0 Then
        LogLine "launch FaustLauncher.exe failed: " & Err.Description
    End If
End Sub

' ==================== Process cleanup ====================

Function GetWmi()
    On Error Resume Next
    Set GetWmi = Nothing
    Err.Clear
    Set GetWmi = GetObject("winmgmts:{impersonationLevel=impersonate}!\\.\root\cimv2")
End Function

Function FindSelfPid()
    On Error Resume Next
    Dim wmi, col, p, cmd, nme
    FindSelfPid = 0
    Set wmi = GetWmi()
    If wmi Is Nothing Then Exit Function
    Err.Clear
    Set col = wmi.ExecQuery("SELECT ProcessId, Name, CommandLine FROM Win32_Process")
    If Err.Number <> 0 Or col Is Nothing Then Exit Function
    For Each p In col
        cmd = ""
        nme = ""
        cmd = SafeStr(p.CommandLine)
        nme = LCase(SafeStr(p.Name))
        If (nme = "wscript.exe" Or nme = "cscript.exe") Then
            If scriptFull <> "" And InStr(1, cmd, scriptFull, vbTextCompare) > 0 Then
                FindSelfPid = CLng(p.ProcessId)
                Exit Function
            End If
            If InStr(1, cmd, scriptName, vbTextCompare) > 0 And _
               stageBase <> "" And InStr(1, cmd, stageBase, vbTextCompare) > 0 Then
                FindSelfPid = CLng(p.ProcessId)
                Exit Function
            End If
        End If
    Next
End Function

Function IsSameVolume(pathA, pathB)
    On Error Resume Next
    Dim a, b
    IsSameVolume = False
    a = LCase(SafeStr(fso.GetDriveName(fso.GetAbsolutePathName(CStr(pathA)))))
    b = LCase(SafeStr(fso.GetDriveName(fso.GetAbsolutePathName(CStr(pathB)))))
    If a <> "" And a = b Then IsSameVolume = True
End Function

Function TrimTrailingSlash(path)
    On Error Resume Next
    Dim text
    text = CStr(path)
    Do While Len(text) > 3 And Right(text, 1) = "\"
        text = Left(text, Len(text) - 1)
    Loop
    TrimTrailingSlash = text
End Function

Function IsUnderPath(path, basePath)
    On Error Resume Next
    Dim p, b
    IsUnderPath = False
    If path = "" Or basePath = "" Then Exit Function
    p = LCase(TrimTrailingSlash(path))
    b = LCase(TrimTrailingSlash(basePath))
    If p = b Then
        IsUnderPath = True
    ElseIf Len(p) > Len(b) And Left(p, Len(b) + 1) = b & "\" Then
        IsUnderPath = True
    End If
End Function

Function ProcessMatchesTarget(pidVal, ppidVal, nme, epath, cmd)
    On Error Resume Next
    Dim low, lowCmd, effective
    ProcessMatchesTarget = False
    low = LCase(SafeStr(nme))
    lowCmd = LCase(SafeStr(cmd))
    epath = SafeStr(epath)
    cmd = SafeStr(cmd)
    If pidVal <= 4 Or pidVal = selfPid Then Exit Function
    If scriptFull <> "" And InStr(1, cmd, scriptFull, vbTextCompare) > 0 Then Exit Function
    If pidNum > 0 And pidVal = pidNum Then
        ProcessMatchesTarget = True
        Exit Function
    End If

    If low = "faustlauncher.exe" Then
        If epath <> "" And IsUnderPath(epath, rootDir) Then
            ProcessMatchesTarget = True
            Exit Function
        End If
        If epath = "" And pidNum = 0 Then
            ProcessMatchesTarget = True
            Exit Function
        End If
    End If

    If epath <> "" And Len(TrimTrailingSlash(rootDir)) > 3 Then
        If IsUnderPath(epath, rootDir) Then
            ProcessMatchesTarget = True
            Exit Function
        End If
    End If

    If cmd <> "" Then
        effective = lowCmd
        If Len(TrimTrailingSlash(rootDir)) > 3 And InStr(1, effective, LCase(TrimTrailingSlash(rootDir)), vbTextCompare) > 0 Then
            ProcessMatchesTarget = True
            Exit Function
        End If
        If stageBase <> "" And InStr(1, effective, LCase(stageBase), vbTextCompare) > 0 Then
            If low = "wscript.exe" Or low = "cscript.exe" Or low = "cmd.exe" Or low = "python.exe" Or low = "pythonw.exe" Then
                ProcessMatchesTarget = True
                Exit Function
            End If
        End If
    End If

    If low = "msedgewebview2.exe" Then
        If InStr(1, lowCmd, "webview-exe-name=faustlauncher", vbTextCompare) > 0 Or _
           InStr(1, lowCmd, "faustlauncher", vbTextCompare) > 0 Then
            ProcessMatchesTarget = True
            Exit Function
        End If
    End If
End Function

Function CollectTargetPids()
    On Error Resume Next
    Dim dict, wmi, col, p, n, i, changed
    Dim pids(), ppids(), names(), paths(), cmds()
    Set dict = CreateObject("Scripting.Dictionary")
    Set CollectTargetPids = dict
    If selfPid = 0 Then selfPid = FindSelfPid()
    Set wmi = GetWmi()
    If wmi Is Nothing Then Exit Function
    Err.Clear
    Set col = wmi.ExecQuery("SELECT ProcessId, ParentProcessId, Name, ExecutablePath, CommandLine FROM Win32_Process")
    If Err.Number <> 0 Or col Is Nothing Then Exit Function
    n = 0
    ReDim pids(0)
    ReDim ppids(0)
    ReDim names(0)
    ReDim paths(0)
    ReDim cmds(0)
    For Each p In col
        ReDim Preserve pids(n)
        ReDim Preserve ppids(n)
        ReDim Preserve names(n)
        ReDim Preserve paths(n)
        ReDim Preserve cmds(n)
        pids(n) = CLng(p.ProcessId)
        ppids(n) = CLng(p.ParentProcessId)
        names(n) = SafeStr(p.Name)
        paths(n) = SafeStr(p.ExecutablePath)
        cmds(n) = SafeStr(p.CommandLine)
        n = n + 1
    Next
    If n = 0 Then Exit Function

    For i = 0 To n - 1
        If ProcessMatchesTarget(pids(i), ppids(i), names(i), paths(i), cmds(i)) Then
            If Not dict.Exists(CStr(pids(i))) Then dict.Add CStr(pids(i)), names(i)
        End If
    Next

    changed = True
    Do While changed
        changed = False
        For i = 0 To n - 1
            If pids(i) > 4 And pids(i) <> selfPid Then
                If Not dict.Exists(CStr(pids(i))) Then
                    If dict.Exists(CStr(ppids(i))) Then
                        dict.Add CStr(pids(i)), names(i)
                        changed = True
                    End If
                End If
            End If
        Next
    Loop
End Function

Sub KillTargetProcesses(reason)
    On Error Resume Next
    Dim dict, wmi, col, proc, key, pidVal, killed, attempt
    If selfPid = 0 Then selfPid = FindSelfPid()
    Set dict = CollectTargetPids()
    If dict.Count = 0 Then Exit Sub
    Set wmi = GetWmi()
    If wmi Is Nothing Then Exit Sub
    killed = ""
    For attempt = 1 To 15
        For Each key In dict.Keys
            pidVal = CLng(key)
            If pidVal <> selfPid Then
                Err.Clear
                Set col = wmi.ExecQuery("SELECT * FROM Win32_Process WHERE ProcessId = " & pidVal)
                If Err.Number = 0 And Not (col Is Nothing) Then
                    For Each proc In col
                        Err.Clear
                        proc.Terminate()
                        If Err.Number = 0 And InStr(killed, " " & pidVal & "(") = 0 Then
                            killed = killed & " " & pidVal & "(" & dict(key) & ")"
                        End If
                    Next
                End If
            End If
        Next
        WScript.Sleep 100
        Set dict = CollectTargetPids()
        If dict.Count = 0 Then Exit For
    Next
    If Len(killed) > 0 Then
        LogLine "terminated processes [" & reason & "]:" & killed
    End If
End Sub

Function IsProcessAlive(pidVal)
    On Error Resume Next
    Dim wmi, col
    IsProcessAlive = False
    Set wmi = GetWmi()
    If wmi Is Nothing Then Exit Function
    Err.Clear
    Set col = wmi.ExecQuery("SELECT ProcessId FROM Win32_Process WHERE ProcessId = " & CLng(pidVal))
    If Err.Number = 0 And Not (col Is Nothing) Then
        If col.Count > 0 Then IsProcessAlive = True
    End If
End Function

Function WaitForLauncherExit(timeoutMs)
    On Error Resume Next
    Dim wmi, waited, alive, dict
    WaitForLauncherExit = False
    If selfPid = 0 Then selfPid = FindSelfPid()
    Set wmi = GetWmi()
    If wmi Is Nothing Then
        LogLine "WMI unavailable, waiting fixed 1500ms"
        WScript.Sleep 1500
        WaitForLauncherExit = True
        Exit Function
    End If

    waited = 0
    Do
        If pidNum > 0 Then
            alive = IsProcessAlive(pidNum)
        Else
            Set dict = CollectTargetPids()
            alive = (dict.Count > 0)
        End If
        If Not alive Then Exit Do
        If waited >= 12000 Then Exit Do
        WScript.Sleep 100
        waited = waited + 100
    Loop

    KillTargetProcesses "after launcher exit"

    waited = 0
    Do
        If pidNum > 0 Then
            alive = IsProcessAlive(pidNum)
        Else
            Set dict = CollectTargetPids()
            alive = (dict.Count > 0)
        End If
        If Not alive Then
            WaitForLauncherExit = True
            Exit Function
        End If
        If waited >= timeoutMs Then
            WaitForLauncherExit = False
            Exit Function
        End If
        If (waited Mod 1000) = 0 Then KillTargetProcesses "waiting process exit"
        WScript.Sleep 100
        waited = waited + 100
    Loop
End Function

' ==================== Commit / rollback helpers ====================

Function CommitFolderTree(stageFolder, relBase)
    On Error Resume Next
    Dim fld, subFd, f, rel
    CommitFolderTree = False
    Set fld = fso.GetFolder(stageFolder)
    For Each f In fld.Files
        rel = relBase & "\" & f.Name
        If Not CommitOneFile(f.Path, rel) Then Exit Function
    Next
    For Each subFd In fld.SubFolders
        If Not CommitFolderTree(subFd.Path, relBase & "\" & subFd.Name) Then Exit Function
    Next
    CommitFolderTree = True
End Function

Function CommitOneFile(srcPath, rel)
    On Error Resume Next
    Dim dest, backup, hadBak
    CommitOneFile = False
    dest = fso.BuildPath(rootDir, rel)
    backup = fso.BuildPath(fso.BuildPath(bakRoot, "dirs"), rel)
    hadBak = False
    If Not EnsureFolderPath(fso.GetParentFolderName(dest)) Then
        lastErrDesc = "create dest folder failed: " & rel
        Exit Function
    End If
    If fso.FileExists(dest) Then
        If Not EnsureFolderPath(fso.GetParentFolderName(backup)) Then
            lastErrDesc = "create backup folder failed: " & rel
            Exit Function
        End If
        If fso.FileExists(backup) Then DeleteFileRetry backup, 20
        If Not MoveFileRetry(dest, backup, 80) Then
            lastErrDesc = "backup file failed: " & rel & ": " & lastErrDesc
            Exit Function
        End If
        hadBak = True
    End If

    ReDim Preserve mergedRels(mergedCount)
    ReDim Preserve mergedHasBak(mergedCount)
    mergedRels(mergedCount) = rel
    mergedHasBak(mergedCount) = hadBak
    mergedCount = mergedCount + 1

    If Not MoveFileRetry(srcPath, dest, 80) Then
        lastErrDesc = "move new file failed: " & rel & ": " & lastErrDesc
        Exit Function
    End If
    CommitOneFile = True
End Function

Sub RollbackCommit()
    On Error Resume Next
    Dim idx, rel, dest, backup, fname, fdest, fbak, bakInternal
    rollbackOk = True

    For idx = mergedCount - 1 To 0 Step -1
        rel = mergedRels(idx)
        dest = fso.BuildPath(rootDir, rel)
        backup = fso.BuildPath(fso.BuildPath(bakRoot, "dirs"), rel)
        If mergedHasBak(idx) Then
            If fso.FileExists(dest) Then DeleteFileRetry dest, 40
            If fso.FileExists(backup) Then
                If Not MoveFileRetry(backup, dest, 80) Then
                    rollbackOk = False
                    LogLine "rollback restore failed: " & rel
                End If
            Else
                rollbackOk = False
                LogLine "rollback backup missing: " & rel
            End If
        Else
            If fso.FileExists(dest) Then
                If Not DeleteFileRetry(dest, 80) Then
                    rollbackOk = False
                    LogLine "rollback delete new file failed: " & rel
                End If
            End If
        End If
    Next

    For idx = 0 To topCount - 1
        fname = topFiles(idx)
        fdest = fso.BuildPath(rootDir, fname)
        fbak = fso.BuildPath(bakRoot, fname)
        If fso.FileExists(fbak) Then
            If fso.FileExists(fdest) Then DeleteFileRetry fdest, 40
            If Not MoveFileRetry(fbak, fdest, 80) Then
                rollbackOk = False
                LogLine "rollback top file failed: " & fname
            End If
        ElseIf idx < committedCount Then
            If fso.FileExists(fdest) Then
                If Not DeleteFileRetry(fdest, 80) Then
                    rollbackOk = False
                    LogLine "rollback delete new top file failed: " & fname
                End If
            End If
        End If
    Next

    bakInternal = fso.BuildPath(bakRoot, "_internal")
    If internalSwapped Then
        If fso.FolderExists(mainInternalRef()) Then DeleteFolderRetry mainInternalRef(), 60
        If fso.FolderExists(bakInternal) Then
            If Not MoveFolderRetry(bakInternal, mainInternalRef(), 80) Then
                rollbackOk = False
                LogLine "rollback _internal failed"
            End If
        End If
    ElseIf Not fso.FolderExists(mainInternalRef()) Then
        If fso.FolderExists(bakInternal) Then
            If Not MoveFolderRetry(bakInternal, mainInternalRef(), 80) Then
                rollbackOk = False
                LogLine "rollback _internal failed"
            End If
        End If
    End If
End Sub

Function mainInternalRef()
    mainInternalRef = fso.BuildPath(rootDir, "_internal")
End Function

Function MergeUserSkins(oldInternalPath, newInternalPath)
    On Error Resume Next
    Dim skinsOld, skinsNew, skin, skinDest
    MergeUserSkins = True
    skinsOld = fso.BuildPath(oldInternalPath, "web\app_skins")
    skinsNew = fso.BuildPath(newInternalPath, "web\app_skins")
    If Not fso.FolderExists(skinsOld) Then Exit Function
    If Not fso.FolderExists(skinsNew) Then
        Err.Clear
        EnsureFolderPath skinsNew
        If Err.Number <> 0 Or Not fso.FolderExists(skinsNew) Then
            MergeUserSkins = False
            Exit Function
        End If
    End If
    Err.Clear
    For Each skin In fso.GetFolder(skinsOld).SubFolders
        skinDest = fso.BuildPath(skinsNew, skin.Name)
        If Not fso.FolderExists(skinDest) Then
            If Not CopyFolderRetry(skin.Path, skinDest, True, retryCount) Then
                MergeUserSkins = False
            End If
        End If
    Next
End Function

Sub CleanupSource()
    On Error Resume Next
    Dim subFd, srcFile
    Err.Clear
    If fso.FolderExists(fso.BuildPath(sourceDir, "_internal")) Then
        DeleteFolderRetry fso.BuildPath(sourceDir, "_internal"), 20
    End If
    For Each subFd In fso.GetFolder(sourceDir).SubFolders
        DeleteFolderRetry subFd.Path, 10
    Next
    For Each srcFile In fso.GetFolder(sourceDir).Files
        If LCase(srcFile.Name) <> LCase(scriptName) Then
            DeleteFileRetry srcFile.Path, 10
        End If
    Next
    DeleteFolderRetry sourceDir, 5
End Sub

Sub CleanupNewSource()
    On Error Resume Next
    Dim srcParent
    If sourceDir = "" Or stageBase = "" Then Exit Sub
    srcParent = fso.GetParentFolderName(sourceDir)
    If srcParent = "" Then Exit Sub
    If LCase(TrimTrailingSlash(srcParent)) = LCase(TrimTrailingSlash(stageBase)) Then Exit Sub
    If IsUnderPath(srcParent, stageBase) Then
        DeleteFolderRetry srcParent, 20
    End If
End Sub

' ==================== Retry helpers ====================

Function CopyFileRetry(src, dst, over, maxTry)
    On Error Resume Next
    Dim n, done
    done = False
    For n = 1 To maxTry
        Err.Clear
        fso.CopyFile src, dst, over
        If Err.Number = 0 Then
            done = True
            Exit For
        End If
        lastErrNumber = Err.Number
        lastErrDesc = Err.Description
        If (n Mod 12) = 0 Then KillTargetProcesses "copy file lock"
        WScript.Sleep 250
    Next
    CopyFileRetry = done
End Function

Function CopyFolderRetry(src, dst, over, maxTry)
    On Error Resume Next
    Dim n, done
    done = False
    For n = 1 To maxTry
        Err.Clear
        fso.CopyFolder src, dst, over
        If Err.Number = 0 Then
            done = True
            Exit For
        End If
        lastErrNumber = Err.Number
        lastErrDesc = Err.Description
        If (n Mod 12) = 0 Then KillTargetProcesses "copy folder lock"
        WScript.Sleep 250
    Next
    CopyFolderRetry = done
End Function

Function MoveFolderRetry(src, dst, maxTry)
    On Error Resume Next
    Dim n, done, copied
    done = False
    copied = False
    For n = 1 To maxTry
        If Not IsSameVolume(src, dst) Then
            ' FSO.MoveFolder cannot move folders across drives (error 70), so
            ' do copy-then-delete: only drop the source after a complete copy,
            ' so a failed move never loses the original folder.
            If Not copied Then
                Err.Clear
                fso.CopyFolder src, dst, True
                If Err.Number = 0 Then
                    copied = True
                Else
                    lastErrNumber = Err.Number
                    lastErrDesc = Err.Description
                    Err.Clear
                    If fso.FolderExists(dst) Then fso.DeleteFolder dst, True
                End If
            End If
            If copied Then
                Err.Clear
                fso.DeleteFolder src, True
                If Err.Number = 0 Or Not fso.FolderExists(src) Then
                    done = True
                    Exit For
                End If
                lastErrNumber = Err.Number
                lastErrDesc = Err.Description
            End If
        Else
            Err.Clear
            fso.MoveFolder src, dst
            If Err.Number = 0 Then
                done = True
                Exit For
            End If
            lastErrNumber = Err.Number
            lastErrDesc = Err.Description
        End If
        If (n Mod 12) = 0 Then KillTargetProcesses "move folder lock"
        WScript.Sleep 250
    Next
    MoveFolderRetry = done
End Function

Function MoveFileRetry(src, dst, maxTry)
    On Error Resume Next
    Dim n, done
    done = False
    For n = 1 To maxTry
        ClearReadOnlyFile src
        If fso.FolderExists(dst) Then
            ' A directory where a file is expected means the old layout is
            ' unexpected; never let MoveFile silently drop the new file into
            ' that directory (that would corrupt the install layout).
            lastErrNumber = 5
            lastErrDesc = "destination is a directory: " & dst
        Else
            ClearReadOnlyFile dst
            Err.Clear
            fso.MoveFile src, dst
            If Err.Number = 0 Then
                done = True
                Exit For
            End If
            lastErrNumber = Err.Number
            lastErrDesc = Err.Description
        End If
        If (n Mod 12) = 0 Then KillTargetProcesses "move file lock"
        WScript.Sleep 250
    Next
    MoveFileRetry = done
End Function

Sub ClearReadOnlyFile(filePath)
    On Error Resume Next
    Dim f
    If filePath = "" Then Exit Sub
    If Not fso.FileExists(filePath) Then Exit Sub
    Set f = fso.GetFile(filePath)
    If (f.Attributes And 1) <> 0 Then
        f.Attributes = f.Attributes And (Not 1)
    End If
End Sub

Function DeleteFolderRetry(path, maxTry)
    On Error Resume Next
    Dim n
    DeleteFolderRetry = True
    If Not fso.FolderExists(path) Then Exit Function
    For n = 1 To maxTry
        Err.Clear
        fso.DeleteFolder path, True
        If Err.Number = 0 Or Not fso.FolderExists(path) Then
            Exit Function
        End If
        lastErrNumber = Err.Number
        lastErrDesc = Err.Description
        If (n Mod 12) = 0 Then KillTargetProcesses "delete folder lock"
        WScript.Sleep 250
    Next
    DeleteFolderRetry = False
End Function

Function DeleteFileRetry(path, maxTry)
    On Error Resume Next
    Dim n
    DeleteFileRetry = True
    If Not fso.FileExists(path) Then Exit Function
    For n = 1 To maxTry
        ClearReadOnlyFile path
        Err.Clear
        fso.DeleteFile path, True
        If Err.Number = 0 Or Not fso.FileExists(path) Then
            Exit Function
        End If
        lastErrNumber = Err.Number
        lastErrDesc = Err.Description
        If (n Mod 12) = 0 Then KillTargetProcesses "delete file lock"
        WScript.Sleep 250
    Next
    DeleteFileRetry = False
End Function

' ==================== ACL normalization ====================
' After an elevated update write-back, files under the install dir may inherit
' an admin-only / owner-less ACL (parent inheritance disabled, or the writer
' identity differs from the game/launcher user). Then the relaunched
' non-elevated launcher cannot read lang translation pack. Normalize the lang
' folder ACL here so the launcher can always read it. Best-effort, never blocks.
Sub NormalizeInstallAcl(rootPath)
    On Error Resume Next
    Dim langPath
    langPath = fso.BuildPath(rootPath, "lang")
    If Not fso.FolderExists(langPath) Then Exit Sub
    Dim ace, cmd
    ace = "*S-1-5-32-545:(OI)(CI)M *S-1-1-0:(OI)(CI)RX *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F"
    cmd = "icacls.exe """ & langPath & """ /grant:r " & ace & " /T /C /Q"
    Dim sh
    Set sh = WshShell.Exec("cmd.exe /c " & cmd)
    Dim t0
    t0 = Timer
    Do While sh.Status = 0
        If Timer - t0 > 90 Then Exit Do
        WScript.Sleep 100
    Loop
    LogLine "normalize lang ACL done (exit=" & sh.ExitCode & ")"
End Sub
