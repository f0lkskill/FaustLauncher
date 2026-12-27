Option Explicit
On Error Resume Next

Dim fso, WshShell
Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")

Dim scriptName, currentDir, up1Dir, up2Dir, rootDir
Dim cacheDir, elevatedArg, isElevated, legacyStage, legacyBak
Dim srcInternal, mainInternal, stageRoot, bakRoot, logPath
Dim topFiles(), topCount, committedCount
Dim internalSwapped, allowCleanupBak, rollbackOk
Dim file, fd, sk, i, name, dest, backup, retryCount

retryCount = 20

scriptName = WScript.ScriptName
currentDir = fso.GetParentFolderName(WScript.ScriptFullName)
up1Dir = fso.GetParentFolderName(currentDir)
up2Dir = fso.GetParentFolderName(up1Dir)
rootDir = fso.GetParentFolderName(up2Dir)

' 本脚本必须位于 <安装根>\cache\new_version\FaustLauncher\ 下，
' 且安装根存在 FaustLauncher.exe 与 _internal（或旧版 web）才算合法。
If LCase(fso.GetFileName(up1Dir)) <> "new_version" Or _
   LCase(fso.GetFileName(up2Dir)) <> "cache" Then
    QuitClean 1
End If
If Not fso.FileExists(fso.BuildPath(rootDir, "FaustLauncher.exe")) Then
    QuitClean 1
End If
If Not fso.FolderExists(fso.BuildPath(rootDir, "_internal")) And _
   Not fso.FolderExists(fso.BuildPath(rootDir, "web")) Then
    QuitClean 1
End If

srcInternal = fso.BuildPath(currentDir, "_internal")
mainInternal = fso.BuildPath(rootDir, "_internal")
cacheDir = fso.BuildPath(rootDir, "cache")
stageRoot = fso.BuildPath(cacheDir, "update_tmp")
bakRoot = fso.BuildPath(cacheDir, "update_bak")
logPath = fso.BuildPath(cacheDir, "updater.log")

If Not fso.FolderExists(cacheDir) Then
    Err.Clear
    fso.CreateFolder cacheDir
End If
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

allowCleanupBak = True
rollbackOk = True
internalSwapped = False
committedCount = 0

LogLine "==== updater 启动 ===="

' 旧启动器在拉起本脚本后会立即退出；有新代码传 PID 就等该 PID 的
' FaustLauncher.exe 消失，旧代码不带参数则等待所有 FaustLauncher.exe 退出。
Dim pidArg, pidNum
pidArg = ""
elevatedArg = "normal"
If WScript.Arguments.Count > 0 Then
    pidArg = Trim(WScript.Arguments(0))
End If
If WScript.Arguments.Count > 1 Then
    elevatedArg = LCase(Trim(WScript.Arguments(1)))
End If
isElevated = (elevatedArg = "elevated")
If IsNumeric(pidArg) Then
    pidNum = CLng(pidArg)
Else
    pidNum = 0
End If
If Not WaitForLauncherExit(pidNum, 30000) Then
    LogLine "等待旧进程退出超时，放弃本次更新（未改动任何安装文件）"
    QuitClean 2
End If

' 上次异常中断可能留下备份：若主 _internal 丢失则先恢复，再清理陈旧临时目录。
If Not fso.FolderExists(mainInternal) And _
   fso.FolderExists(fso.BuildPath(bakRoot, "_internal")) Then
    If MoveFolderRetry(fso.BuildPath(bakRoot, "_internal"), mainInternal, 40) Then
        LogLine "恢复上次中断留下的 _internal 备份"
    End If
End If
If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 10
If fso.FolderExists(bakRoot) Then
    If fso.FolderExists(mainInternal) Then
        MergeUserSkins fso.BuildPath(bakRoot, "_internal"), mainInternal
    End If
    DeleteFolderRetry bakRoot, 10
End If

' 更新前校验新包完整性（任何改动之前）。
If Not fso.FileExists(fso.BuildPath(currentDir, "FaustLauncher.exe")) Then
    AbortUpdate "更新包缺少 FaustLauncher.exe", True
End If
If Not fso.FileExists(fso.BuildPath(srcInternal, "web\app\index.html")) And _
   Not fso.FileExists(fso.BuildPath(currentDir, "web\app\index.html")) Then
    AbortUpdate "更新包缺少前端页面 index.html", True
End If

' ========== 1) 暂存：先完整复制到临时目录，不碰现有安装 ==========
Err.Clear
fso.CreateFolder stageRoot
If Not fso.FolderExists(stageRoot) Then
    AbortUpdate "无法创建临时目录 " & stageRoot, True
End If

topCount = 0
ReDim topFiles(0)
For Each file In fso.GetFolder(currentDir).Files
    If LCase(file.Name) <> LCase(scriptName) Then
        If Not CopyFileRetry(file.Path, fso.BuildPath(stageRoot, file.Name), True, retryCount) Then
            AbortUpdate "暂存顶层文件失败: " & file.Name, True
        End If
        ReDim Preserve topFiles(topCount)
        topFiles(topCount) = file.Name
        topCount = topCount + 1
    End If
Next

Dim stagedInternal
stagedInternal = fso.BuildPath(stageRoot, "_internal")
If fso.FolderExists(srcInternal) Then
    Dim okCopy
    okCopy = False
    For i = 1 To 5
        If fso.FolderExists(stagedInternal) Then DeleteFolderRetry stagedInternal, 5
        Err.Clear
        fso.CopyFolder srcInternal, stagedInternal, True
        If Err.Number = 0 And fso.FolderExists(stagedInternal) Then
            okCopy = True
            Exit For
        End If
        WScript.Sleep 300
    Next
    If Not okCopy Then
        AbortUpdate "暂存 _internal 失败: " & Err.Description, True
    End If
End If

' ========== 2) 提交：旧内容进备份区，新内容就位；任何一步失败整体回滚 ==========
Err.Clear
fso.CreateFolder bakRoot
If Not fso.FolderExists(bakRoot) Then
    AbortUpdate "无法创建备份目录 " & bakRoot, True
End If

Dim commitError
commitError = ""
If fso.FolderExists(stagedInternal) Then
    If fso.FolderExists(mainInternal) Then
        If Not MoveFolderRetry(mainInternal, fso.BuildPath(bakRoot, "_internal"), 40) Then
            commitError = "无法备份旧 _internal: " & Err.Description
        End If
    End If
    If commitError = "" Then
        If MoveFolderRetry(stagedInternal, mainInternal, 40) Then
            internalSwapped = True
        Else
            commitError = "无法启用新 _internal: " & Err.Description
        End If
    End If
End If

If commitError = "" Then
    For i = 0 To topCount - 1
        name = topFiles(i)
        dest = fso.BuildPath(rootDir, name)
        backup = fso.BuildPath(bakRoot, name)
        If fso.FileExists(dest) Then
            If Not MoveFileRetry(dest, backup, 40) Then
                commitError = "无法备份旧文件 " & name & ": " & Err.Description
                Exit For
            End If
        End If
        If Not MoveFileRetry(fso.BuildPath(stageRoot, name), dest, 40) Then
            commitError = "无法写入新文件 " & name & ": " & Err.Description
            Exit For
        End If
        committedCount = committedCount + 1
    Next
End If

If commitError <> "" Then
    LogLine "提交失败，开始回滚: " & commitError
    RollbackCommit
    If rollbackOk Then
        LogLine "回滚完成，已恢复旧版本文件"
        AbortUpdate commitError, True
    Else
        allowCleanupBak = False
        LogLine "回滚未完全成功，备份保留在 " & bakRoot
        MsgBox "FaustLauncher 更新失败，且自动回滚未能完全完成。" & vbCrLf & _
               "旧版本备份已保留在：" & vbCrLf & bakRoot & vbCrLf & vbCrLf & _
               "详见日志：" & logPath, 16, "FaustLauncher 更新失败"
        AbortUpdate commitError, True
    End If
End If

' ========== 3) 迁移旧 _internal 里用户下载的皮肤 ==========
Dim skinsOk
skinsOk = True
If fso.FolderExists(fso.BuildPath(bakRoot, "_internal")) And _
   fso.FolderExists(mainInternal) Then
    skinsOk = MergeUserSkins(fso.BuildPath(bakRoot, "_internal"), mainInternal)
End If
If Not skinsOk Then
    allowCleanupBak = False
    LogLine "迁移用户皮肤失败，旧 _internal 备份保留在 " & bakRoot
Else
    If fso.FolderExists(bakRoot) Then
        If Not DeleteFolderRetry(bakRoot, 20) Then
            LogLine "旧版本备份清理失败（不影响使用）: " & bakRoot
        End If
    End If
End If

' ========== 4) 合并其余子目录（保留用户设置/Mod/语言包） ==========
Dim mergeErrors
mergeErrors = ""
For Each fd In fso.GetFolder(currentDir).SubFolders
    If LCase(fd.Name) <> "_internal" Then
        dest = fso.BuildPath(rootDir, fd.Name)
        If Not CopyFolderRetry(fd.Path, dest, True, retryCount) Then
            mergeErrors = mergeErrors & fd.Name & "(" & Err.Description & ") "
        End If
    End If
Next
If mergeErrors <> "" Then
    LogLine "部分数据目录合并失败: " & mergeErrors
Else
    LogLine "数据目录合并完成"
End If

' ========== 5) 清理暂存与下载缓存，启动新版本 ==========
If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 10
CleanupSource
LogLine "更新完成，启动 " & fso.BuildPath(rootDir, "FaustLauncher.exe")
LaunchLauncher
QuitClean 0

' ==================== 子过程与函数 ====================

Sub QuitClean(code)
    On Error Resume Next
    Set fso = Nothing
    Set WshShell = Nothing
    WScript.Quit code
End Sub

Sub LogLine(msg)
    On Error Resume Next
    Dim f
    Err.Clear
    Set f = fso.OpenTextFile(logPath, 8, True, -1)
    If Err.Number = 0 And Not (f Is Nothing) Then
        f.WriteLine Now & "  " & msg
        f.Close
    End If
End Sub

Sub AbortUpdate(msg, relaunch)
    On Error Resume Next
    LogLine "更新失败: " & msg
    If fso.FolderExists(stageRoot) Then DeleteFolderRetry stageRoot, 10
    If allowCleanupBak And fso.FolderExists(bakRoot) Then DeleteFolderRetry bakRoot, 10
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
        LogLine "未找到可启动的 FaustLauncher.exe"
        Exit Sub
    End If
    Err.Clear
    WshShell.CurrentDirectory = rootDir
    If isElevated Then
        ' 提权更新器通过 explorer.exe 重新拉起启动器，避免新进程继续继承管理员权限
        WshShell.Run "explorer.exe """ & exe & """", 1, False
    Else
        WshShell.Run """" & exe & """", 1, False
    End If
    If Err.Number <> 0 Then
        Err.Clear
        WshShell.Run """" & exe & """", 1, False
    End If
    If Err.Number <> 0 Then
        LogLine "启动 FaustLauncher.exe 失败: " & Err.Description
    End If
End Sub

Function WaitForLauncherExit(pidNum, timeoutMs)
    On Error Resume Next
    Dim wmi, col, query, waited
    WaitForLauncherExit = False
    Set wmi = Nothing
    Err.Clear
    Set wmi = GetObject("winmgmts:{impersonationLevel=impersonate}!\\.\root\cimv2")
    If Err.Number <> 0 Or wmi Is Nothing Then
        ' 极端环境 WMI 不可用：短暂停后依靠文件操作的锁重试兜底
        WScript.Sleep 1500
        WaitForLauncherExit = True
        Exit Function
    End If
    waited = 0
    Do
        If pidNum > 0 Then
            query = "SELECT ProcessId FROM Win32_Process WHERE Name = 'FaustLauncher.exe' AND ProcessId = " & pidNum
        Else
            query = "SELECT ProcessId FROM Win32_Process WHERE Name = 'FaustLauncher.exe'"
        End If
        Set col = Nothing
        Err.Clear
        Set col = wmi.ExecQuery(query)
        If Err.Number = 0 And Not (col Is Nothing) Then
            If col.Count = 0 Then
                WaitForLauncherExit = True
                Exit Function
            End If
        End If
        If waited >= timeoutMs Then
            WaitForLauncherExit = False
            Exit Function
        End If
        WScript.Sleep 100
        waited = waited + 100
    Loop
End Function

Sub RollbackCommit()
    On Error Resume Next
    Dim idx, fname, fdest, fbak, bakInternal
    rollbackOk = True
    For idx = 0 To topCount - 1
        fname = topFiles(idx)
        fdest = fso.BuildPath(rootDir, fname)
        fbak = fso.BuildPath(bakRoot, fname)
        If fso.FileExists(fbak) Then
            If fso.FileExists(fdest) Then DeleteFileRetry fdest, 20
            If Not MoveFileRetry(fbak, fdest, 40) Then
                rollbackOk = False
                LogLine "回滚文件失败: " & fname
            End If
        ElseIf idx < committedCount Then
            If fso.FileExists(fdest) Then DeleteFileRetry fdest, 20
        End If
    Next
    bakInternal = fso.BuildPath(bakRoot, "_internal")
    If internalSwapped Then
        If fso.FolderExists(mainInternal) Then DeleteFolderRetry mainInternal, 40
        If fso.FolderExists(bakInternal) Then
            If Not MoveFolderRetry(bakInternal, mainInternal, 40) Then
                rollbackOk = False
                LogLine "回滚 _internal 失败"
            End If
        End If
    ElseIf Not fso.FolderExists(mainInternal) Then
        If fso.FolderExists(bakInternal) Then
            If Not MoveFolderRetry(bakInternal, mainInternal, 40) Then
                rollbackOk = False
                LogLine "恢复 _internal 失败"
            End If
        End If
    End If
End Sub

Function MergeUserSkins(oldInternalPath, newInternalPath)
    On Error Resume Next
    Dim skinsOld, skinsNew, skin, skinDest
    MergeUserSkins = True
    skinsOld = fso.BuildPath(oldInternalPath, "web\app_skins")
    skinsNew = fso.BuildPath(newInternalPath, "web\app_skins")
    If Not fso.FolderExists(skinsOld) Then Exit Function
    If Not fso.FolderExists(skinsNew) Then
        Err.Clear
        fso.CreateFolder skinsNew
        If Err.Number <> 0 Then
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
    If fso.FolderExists(fso.BuildPath(currentDir, "_internal")) Then
        DeleteFolderRetry fso.BuildPath(currentDir, "_internal"), 10
    End If
    For Each subFd In fso.GetFolder(currentDir).SubFolders
        DeleteFolderRetry subFd.Path, 5
    Next
    For Each srcFile In fso.GetFolder(currentDir).Files
        If LCase(srcFile.Name) <> LCase(scriptName) Then
            DeleteFileRetry srcFile.Path, 5
        End If
    Next
    DeleteFolderRetry currentDir, 2
End Sub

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
        WScript.Sleep 250
    Next
    CopyFolderRetry = done
End Function

Function MoveFolderRetry(src, dst, maxTry)
    On Error Resume Next
    Dim n, done
    done = False
    For n = 1 To maxTry
        Err.Clear
        fso.MoveFolder src, dst
        If Err.Number = 0 Then
            done = True
            Exit For
        End If
        WScript.Sleep 250
    Next
    MoveFolderRetry = done
End Function

Function MoveFileRetry(src, dst, maxTry)
    On Error Resume Next
    Dim n, done
    done = False
    For n = 1 To maxTry
        Err.Clear
        fso.MoveFile src, dst
        If Err.Number = 0 Then
            done = True
            Exit For
        End If
        WScript.Sleep 250
    Next
    MoveFileRetry = done
End Function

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
        Err.Clear
        fso.DeleteFile path, True
        If Err.Number = 0 Or Not fso.FileExists(path) Then
            Exit Function
        End If
        WScript.Sleep 250
    Next
    DeleteFileRetry = False
End Function
