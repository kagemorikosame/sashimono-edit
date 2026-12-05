<#
AviUtl2 に .aup2 を開かせて、メニューの一覧を読む・保存し直させる 画面の操作の本体
（tools/aup2_probes.py から呼ぶ）

手で走らせず、入口の aup2_probes.py を使う 入口が AviUtl2 の開いていないことを確かめ、
設定のファイルの控えを取り、終わったあとに戻して確かめる（aviutl2_export.py と同じ）

Mode
  Menus  〔現在のフレームにメディアオブジェクトを追加〕〔現在のフレームにフィルタオブジェクトを追加〕
         〔オブジェクトにフィルタ効果を追加〕が出す一覧を読み、Out へ書く フィルタ効果の一覧は
         選んでいるオブジェクト（.aup2 の focus=1）の種類で変わるので、入口が選ぶ物を変えて何度か呼ぶ
  Save   〔プロジェクトを保存〕を押し、AviUtl2 が書き直した .aup2 を残す 名前だけを書いた効果の
         項目は、AviUtl2 が既定の値で埋めて書く

AviUtl2 v2.1.6a で確かめたこと（#460）
  - 3 つの一覧は主の窓の WM_COMMAND で出る右クリックの形のメニュー（窓の種類 #32768）
    MN_GETHMENU で HMENU を受け取り、GetMenuStringW で名前をたどれる 番号はプラグインの
    並びで変わるので、主の窓のメニューから名前で引く
  - 開いた直後に AviUtl2 が中身を整え直すと題名の末尾に * が付く 題名は * を除いて比べる
  - 閉じるときに保存を尋ねる窓が出ることがある 〔いいえ〕を押す（Save では保存を済ませてある）

BOM 付きの UTF-8 で置く（aviutl2_export.ps1 と同じ罠）
終了コード 0 できた / 1 できなかった
#>
param(
    [Parameter(Mandatory = $true)][string]$Aviutl2,
    [Parameter(Mandatory = $true)][string]$Project,
    [Parameter(Mandatory = $true)][ValidateSet('Menus', 'Save')][string]$Mode,
    [string]$Out = ''
)

$ErrorActionPreference = 'Stop'
$script:StandardOutput = [Console]::OpenStandardOutput()

function Say([string]$Text) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text + "`n")
    $script:StandardOutput.Write($bytes, 0, $bytes.Length)
    $script:StandardOutput.Flush()
}

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -Namespace SashimonoAup2 -Name Native -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", EntryPoint = "PostMessageW")]
public static extern bool Post(System.IntPtr hWnd, int msg, System.IntPtr wParam, System.IntPtr lParam);
[System.Runtime.InteropServices.DllImport("user32.dll", EntryPoint = "SendMessageW")]
public static extern System.IntPtr Send(System.IntPtr hWnd, int msg, System.IntPtr wParam, System.IntPtr lParam);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern System.IntPtr GetMenu(System.IntPtr hWnd);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern int GetMenuItemCount(System.IntPtr hMenu);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern System.IntPtr GetSubMenu(System.IntPtr hMenu, int nPos);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern uint GetMenuItemID(System.IntPtr hMenu, int nPos);
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern int GetMenuStringW(System.IntPtr hMenu, uint uIDItem, System.Text.StringBuilder lpString, int cchMax, uint flags);
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr FindWindowExW(System.IntPtr parent, System.IntPtr after, string className, string windowName);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern uint GetWindowThreadProcessId(System.IntPtr hWnd, out uint processId);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool IsWindowVisible(System.IntPtr hWnd);
'@

$Uia = 'System.Windows.Automation.AutomationElement' -as [type]
$Scope = 'System.Windows.Automation.TreeScope' -as [type]
$NativeApi = 'SashimonoAup2.Native' -as [type]

$WM_CLOSE = 0x0010
$WM_KEYDOWN = 0x0100
$WM_COMMAND = 0x0111
$WM_CANCELMODE = 0x001F
$MN_GETHMENU = 0x01E1
$BM_CLICK = 0x00F5
$VK_ESCAPE = 0x1B
$MF_BYPOSITION = 0x400
$MainClass = 'aviutl2Manager'
$ProjectName = [System.IO.Path]::GetFileName($Project)
# 一覧の名前と、Out に書くときの見出し 見出しは入口（aup2_probes.py）が読む
$Lists = [ordered]@{
    'media'  = @('編集', '現在のフレームにメディアオブジェクトを追加')
    'filter_object' = @('編集', '現在のフレームにフィルタオブジェクトを追加')
    'filter' = @('編集', 'オブジェクトにフィルタ効果を追加')
}
$SavePath = @('ファイル', 'プロジェクトを保存')
$LoadSeconds = 180
$WaitSeconds = 30

function New-Condition($Property, $Value) {
    return New-Object System.Windows.Automation.PropertyCondition($Property, $Value)
}

$script:Process = $null

function Get-TopWindows {
    return @($Uia::RootElement.FindAll($Scope::Children, (New-Condition $Uia::ProcessIdProperty $script:Process.Id)))
}

function Wait-MainWindow {
    $until = (Get-Date).AddSeconds($LoadSeconds)
    while ((Get-Date) -lt $until) {
        $script:Process.Refresh()
        if ($script:Process.HasExited) { throw '起動した AviUtl2 が主の窓を出さずに終わった' }
        foreach ($window in Get-TopWindows) {
            try {
                # 読み込みで中身を整え直すと題名の末尾に * が付く どちらも読み込み終わり
                if ($window.Current.ClassName -eq $MainClass -and $window.Current.Name.TrimEnd('*') -eq $ProjectName) { return $window }
            } catch { }
        }
        Start-Sleep -Milliseconds 500
    }
    throw "AviUtl2 の題名が「$ProjectName」になるのを $LoadSeconds 秒待ったがならない"
}

function Get-MenuText($Menu, [int]$Position) {
    $buffer = New-Object System.Text.StringBuilder 512
    [void]$NativeApi::GetMenuStringW($Menu, [uint32]$Position, $buffer, $buffer.Capacity, $MF_BYPOSITION)
    return $buffer.ToString().Split("`t")[0]
}

function Find-MenuCommand($Main, [string[]]$Path) {
    $menu = $NativeApi::GetMenu([System.IntPtr]$Main.Current.NativeWindowHandle)
    for ($depth = 0; $depth -lt $Path.Count; $depth++) {
        $found = $false
        $count = $NativeApi::GetMenuItemCount($menu)
        for ($position = 0; $position -lt $count; $position++) {
            if ((Get-MenuText $menu $position) -ne $Path[$depth]) { continue }
            if ($depth -eq $Path.Count - 1) { return [int]$NativeApi::GetMenuItemID($menu, $position) }
            $menu = $NativeApi::GetSubMenu($menu, $position)
            $found = $true
            break
        }
        if (-not $found) { throw "メニューに〔$($Path[$depth])〕が見つからない" }
    }
    throw 'メニューをたどれなかった'
}

function Read-Menu($Menu, [int]$Depth) {
    # 入れ子は字下げのタブの数で表す 区切り線（名前が空）は飛ばす
    $count = $NativeApi::GetMenuItemCount($Menu)
    for ($position = 0; $position -lt $count; $position++) {
        $text = Get-MenuText $Menu $position
        $sub = $NativeApi::GetSubMenu($Menu, $position)
        if ($text) { ("`t" * $Depth) + $text }
        if ($sub -ne [System.IntPtr]::Zero) { Read-Menu $sub ($Depth + 1) }
    }
}

function Find-Popup {
    # 右クリックの形のメニューは主の窓の子ではなく、デスクトップの直下に出る
    $previous = [System.IntPtr]::Zero
    for ($index = 0; $index -lt 50; $index++) {
        $window = $NativeApi::FindWindowExW([System.IntPtr]::Zero, $previous, '#32768', $null)
        if ($window -eq [System.IntPtr]::Zero) { return $window }
        $owner = [uint32]0
        [void]$NativeApi::GetWindowThreadProcessId($window, [ref]$owner)
        if ($owner -eq $script:Process.Id -and $NativeApi::IsWindowVisible($window)) { return $window }
        $previous = $window
    }
    return [System.IntPtr]::Zero
}

function Read-List($Main, [string[]]$Path) {
    $handle = [System.IntPtr]$Main.Current.NativeWindowHandle
    $command = Find-MenuCommand $Main $Path
    [void]$NativeApi::Post($handle, $WM_COMMAND, [System.IntPtr]$command, [System.IntPtr]::Zero)
    $popup = [System.IntPtr]::Zero
    $until = (Get-Date).AddSeconds(6)
    while ($popup -eq [System.IntPtr]::Zero -and (Get-Date) -lt $until) {
        Start-Sleep -Milliseconds 300
        $popup = Find-Popup
    }
    # 入口は必ずオブジェクトを選んだプロジェクトを渡す 出ないのは失敗で、空の一覧として
    # 返すと、その種類の物を 1 つも並べない見本が「できた」ことになる（PR #590 の CodeRabbit の指摘）
    if ($popup -eq [System.IntPtr]::Zero) { throw "〔$($Path[-1])〕の一覧が 6 秒待っても出ない" }
    $menu = $NativeApi::Send($popup, $MN_GETHMENU, [System.IntPtr]::Zero, [System.IntPtr]::Zero)
    $lines = @(Read-Menu $menu 0)
    # 何も選ばずに閉じる 選ぶと、その物がプロジェクトへ足される
    [void]$NativeApi::Post($popup, $WM_KEYDOWN, [System.IntPtr]$VK_ESCAPE, [System.IntPtr]::Zero)
    Start-Sleep -Milliseconds 500
    [void]$NativeApi::Post($handle, $WM_CANCELMODE, [System.IntPtr]::Zero, [System.IntPtr]::Zero)
    Start-Sleep -Seconds 1
    return $lines
}

function Save-Project($Main) {
    $before = (Get-Item -LiteralPath $Project).LastWriteTimeUtc
    $command = Find-MenuCommand $Main $SavePath
    [void]$NativeApi::Post([System.IntPtr]$Main.Current.NativeWindowHandle, $WM_COMMAND, [System.IntPtr]$command, [System.IntPtr]::Zero)
    $until = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $until) {
        Start-Sleep -Milliseconds 500
        if ((Get-Item -LiteralPath $Project).LastWriteTimeUtc -ne $before) {
            # 書き終えるまで少し待つ 書きかけを読むと節が途中で切れる
            Start-Sleep -Seconds 2
            return
        }
    }
    throw "〔プロジェクトを保存〕を押しても $WaitSeconds 秒 $ProjectName が書き直されない"
}

function Close-Aviutl2($Main) {
    if ($Main) {
        [void]$NativeApi::Post([System.IntPtr]$Main.Current.NativeWindowHandle, $WM_CLOSE, [System.IntPtr]::Zero, [System.IntPtr]::Zero)
    }
    $until = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $until) {
        $script:Process.Refresh()
        if ($script:Process.HasExited) { return }
        if ($Main) {
            try {
                # 保存を尋ねる窓 Menus は何も変えていないので保存しない Save は保存を済ませてある
                $no = $Main.FindFirst($Scope::Descendants, (New-Condition $Uia::NameProperty 'いいえ(N)'))
                if ($no) { [void]$NativeApi::Post([System.IntPtr]$no.Current.NativeWindowHandle, $BM_CLICK, [System.IntPtr]::Zero, [System.IntPtr]::Zero) }
            } catch { }
        }
        Start-Sleep -Milliseconds 500
    }
    throw "AviUtl2 が $WaitSeconds 秒で閉じない 確かめる窓が出ていないか画面を見てください"
}

if (@(Get-Process -Name ([System.IO.Path]::GetFileNameWithoutExtension($Aviutl2)) -ErrorAction SilentlyContinue).Count) {
    Say 'AviUtl2 が既に開いています 閉じてから走らせてください'
    exit 1
}

$exitCode = 1
$main = $null
try {
    Say "AviUtl2 を起動します $Aviutl2"
    $script:Process = Start-Process -FilePath $Aviutl2 -ArgumentList ('"' + $Project + '"') -PassThru
    $main = Wait-MainWindow
    Say "プロジェクトが開きました $ProjectName"
    Start-Sleep -Seconds 2
    if ($Mode -eq 'Menus') {
        $written = @()
        foreach ($name in $Lists.Keys) {
            $written += "### $name"
            $written += @(Read-List $main $Lists[$name])
        }
        [System.IO.File]::WriteAllLines($Out, [string[]]$written, (New-Object System.Text.UTF8Encoding $false))
        Say "一覧を書きました $Out"
    } else {
        Save-Project $main
        Say "保存させました $Project"
    }
    $exitCode = 0
} catch {
    Say "できませんでした $($_.Exception.Message)"
    $exitCode = 1
} finally {
    if ($script:Process) {
        try {
            Close-Aviutl2 $main
        } catch {
            Say "AviUtl2 を閉じられませんでした $($_.Exception.Message)"
            $exitCode = 1
        }
    }
}
exit $exitCode
