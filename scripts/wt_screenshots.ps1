# ⑤ 批走查截图：headless Edge + CDP，登录态页面留档（一次性工具脚本，不进 CI）
# R-⑤-08：账号口令经环境变量注入（WALKTHROUGH_USER / WALKTHROUGH_PASSWORD），
# 脚本不含明文口令；缺省即报错退出。仅用于本机 staging 走查留档。
param(
  [string]$OutDir = "D:\ai_project\fitness_helper_agent\wt-shots-tmp",
  [int]$Port = 9223
)
$WtUser = $env:WALKTHROUGH_USER
$WtPassword = $env:WALKTHROUGH_PASSWORD
if (-not $WtUser -or -not $WtPassword) {
  throw "请经环境变量提供 WALKTHROUGH_USER / WALKTHROUGH_PASSWORD（R-⑤-08）"
}
$ErrorActionPreference = "Stop"

# 1. 找到页面目标的 ws URL
$targets = Invoke-RestMethod "http://localhost:$Port/json/list"
$page = $targets | Where-Object { $_.type -eq "page" -and $_.url -like "*localhost:8080*" } | Select-Object -First 1
if (-not $page) { throw "no page target" }
Write-Host "target: $($page.url)"

$ws = New-Object System.Net.WebSockets.ClientWebSocket
$cts = New-Object System.Threading.CancellationTokenSource(15000)
$ws.ConnectAsync((New-Object System.Uri($page.webSocketDebuggerUrl)), $cts.Token).Wait()
Write-Host "ws connected"

$script:msgId = 0
function Send-Cmd([string]$method, [hashtable]$params) {
  $script:msgId++
  $payload = @{ id = $script:msgId; method = $method; params = $params } | ConvertTo-Json -Depth 6 -Compress
  $bytes = [Text.Encoding]::UTF8.GetBytes($payload)
  $seg = New-Object ArraySegment[byte](,$bytes)
  $ws.SendAsync($seg, [System.Net.WebSockets.WebSocketMessageType]::Text, $true, [System.Threading.CancellationToken]::None).Wait()
  return $script:msgId
}
function Receive-Json([int]$wantId, [int]$timeoutMs = 20000) {
  $deadline = (Get-Date).AddMilliseconds($timeoutMs)
  $ms = New-Object IO.MemoryStream
  $buf = New-Object byte[] 65536
  while ((Get-Date) -lt $deadline) {
    $remain = [int](($deadline - (Get-Date)).TotalMilliseconds); if ($remain -lt 100) { $remain = 100 }
    $ct = New-Object System.Threading.CancellationTokenSource($remain)
    $seg = New-Object ArraySegment[byte](,$buf)
    $res = $ws.ReceiveAsync($seg, $ct.Token).Result
    $ms.Write($buf, 0, $res.Count)
    if ($res.EndOfMessage) {
      $text = [Text.Encoding]::UTF8.GetString($ms.ToArray())
      $ms.SetLength(0)
      $obj = $text | ConvertFrom-Json
      if ($obj.id -eq $wantId) { return $obj }
    }
  }
  throw "timeout waiting for msg $wantId"
}
function Eval-Js([string]$js, [int]$timeoutMs = 20000) {
  $id = Send-Cmd "Runtime.evaluate" @{ expression = $js; awaitPromise = $true; returnByValue = $true }
  $r = Receive-Json $id $timeoutMs
  if ($r.result.exceptionDetails) { throw "JS error: $(($r.result.exceptionDetails | ConvertTo-Json -Depth 6 -Compress))" }
  return $r.result.result.value
}
function Shot([string]$name) {
  Start-Sleep -Seconds 1
  if (-not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
  }
  $id = Send-Cmd "Page.captureScreenshot" @{ format = "png" }
  $r = Receive-Json $id 60000
  $path = Join-Path $OutDir $name
  [IO.File]::WriteAllBytes($path, [Convert]::FromBase64String($r.result.data))
  Write-Host "saved $path ($([IO.FileInfo]::new($path).Length) bytes)"
}
function Go([string]$url, [int]$wait = 4) {
  $id = Send-Cmd "Page.navigate" @{ url = $url }
  Receive-Json $id 10000 | Out-Null
  Start-Sleep -Seconds $wait
}

# 2. 登录（refresh cookie 入 profile）
$loginJs = 'fetch("/api/v1/auth/login",{method:"POST",headers:{"Content-Type":"application/json"},' +
  'body:JSON.stringify({username:' + ($WtUser | ConvertTo-Json -Compress) + ',' +
  'password:' + ($WtPassword | ConvertTo-Json -Compress) + '})}).then(r=>r.status)'
$loginStatus = Eval-Js $loginJs
Write-Host "login status: $loginStatus"

# 3. 数据权利页
Go "http://localhost:8080/rights" 5
Shot "shot-rights.png"

# 4. 记忆页（已确认"来源 agent"条目 + pending 空）
Go "http://localhost:8080/memories" 5
Shot "shot-memories.png"

# 5. 对话页（会话历史与计划痕迹）
Go "http://localhost:8080/chat" 5
Shot "shot-chat.png"

# 6. 注册表单（隐私条款全文）
Go "http://localhost:8080/" 4
Eval-Js '(()=>{const b=[...document.querySelectorAll("button")].find(x=>x.textContent.trim()==="注册");if(b){b.click();return "clicked"}return "no"})()' | Out-Null
Start-Sleep -Seconds 1
Shot "shot-register-clauses.png"

$ws.CloseAsync([System.Net.WebSockets.WebSocketCloseStatus]::NormalClosure, "done", [System.Threading.CancellationToken]::None).Wait()
Write-Host "ALL DONE"
