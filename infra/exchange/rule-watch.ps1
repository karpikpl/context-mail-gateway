<#
.SYNOPSIS
  Read only: checks that Exchange Online still routes external mail to the gateway, and prints one
  line for the log alert `cmg-routing-rule-changed` (infra/exchange/rule-watch.sh creates both).

  Threat model T4: an admin who disables, edits or outranks the routing rule sends mail around the
  gateway, and nothing in the gateway notices. This job does: every 15 minutes it reads the rule and
  the connector and prints

    rule-watch {"status": "ok" | "alert", "reasons": [...], ...}

  The alert fires on any "alert" line, and when no rule-watch line arrived for 45 minutes (the job
  itself stopped or lost its access).

  Sign-in, no secret: the job's user-assigned managed identity gets a token for
  api://AzureADTokenExchange, which an app registration trusts as a federated credential; the app
  holds Exchange.ManageAsApp and is in an Exchange role group with View-Only Configuration only.

  Settings (environment): RW_TENANT_ID, RW_APP_ID (the app), RW_ORGANIZATION (<tenant>.onmicrosoft.com),
  RW_RULE (the routing rule's name), RW_CONNECTOR (the gateway connector's name), AZURE_CLIENT_ID (the
  managed identity), RW_EXPECT_STATE (default Enabled; a test run sets Disabled to make the live,
  enabled rule look wrong and fire the alert without touching the rule).
#>
$ErrorActionPreference = 'Stop'
$out = [ordered]@{ status = 'alert'; reasons = @(); rule = $env:RW_RULE; at = (Get-Date).ToUniversalTime().ToString('o') }
function Emit { Write-Output ('rule-watch ' + ($out | ConvertTo-Json -Compress -Depth 4)) }
try {
  $expect = if ($env:RW_EXPECT_STATE) { $env:RW_EXPECT_STATE } else { 'Enabled' }
  $mi = Invoke-RestMethod -Headers @{ 'X-IDENTITY-HEADER' = $env:IDENTITY_HEADER } -Uri (
    "$($env:IDENTITY_ENDPOINT)?api-version=2019-08-01&resource=api://AzureADTokenExchange&client_id=$($env:AZURE_CLIENT_ID)")
  $tok = Invoke-RestMethod -Method Post -Uri "https://login.microsoftonline.com/$($env:RW_TENANT_ID)/oauth2/v2.0/token" -Body @{
    client_id = $env:RW_APP_ID; scope = 'https://outlook.office365.com/.default'; grant_type = 'client_credentials'
    client_assertion_type = 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer'; client_assertion = $mi.access_token }
  if (-not (Get-Module -ListAvailable ExchangeOnlineManagement)) {
    Install-Module ExchangeOnlineManagement -Scope CurrentUser -Force -AllowClobber -RequiredVersion 3.7.1 | Out-Null }
  Import-Module ExchangeOnlineManagement
  Connect-ExchangeOnline -AccessToken $tok.access_token -Organization $env:RW_ORGANIZATION -ShowBanner:$false
  $rules = @(Get-TransportRule -ResultSize Unlimited)
  $r = $rules | Where-Object Name -eq $env:RW_RULE
  $c = Get-OutboundConnector -Identity $env:RW_CONNECTOR -ErrorAction SilentlyContinue
  if (-not $r) { $out.reasons += 'rule missing' } else {
    $out.state = "$($r.State)"; $out.mode = "$($r.Mode)"; $out.priority = $r.Priority
    $out.routes_to = "$($r.RouteMessageOutboundConnector)"
    if ("$($r.State)" -ne $expect) { $out.reasons += "rule state $($r.State), expected $expect" }
    if ("$($r.Mode)" -ne 'Enforce') { $out.reasons += "rule mode $($r.Mode)" }
    if ("$($r.RouteMessageOutboundConnector)" -ne $env:RW_CONNECTOR) { $out.reasons += 'rule no longer routes to the gateway connector' }
    # An enabled rule ahead of it that stops processing or routes elsewhere takes the mail first.
    $ahead = @($rules | Where-Object { $_.Priority -lt $r.Priority -and "$($_.State)" -eq 'Enabled' -and
      ($_.StopRuleProcessing -or ($_.RouteMessageOutboundConnector -and "$($_.RouteMessageOutboundConnector)" -ne $env:RW_CONNECTOR)) })
    if ($ahead) { $out.reasons += "enabled rule ahead that stops or reroutes: $(($ahead.Name) -join ', ')" }
    # What the rule applies to and its exceptions, as a digest: a change shows up as a new value.
    $shape = ($r | Select-Object FromMemberOf, SentToScope, ExceptIfFromMemberOf, ExceptIfSentTo, ExceptIfRecipientDomainIs,
      ExceptIfHeaderContainsMessageHeader, ExceptIfSubjectContainsWords, ExceptIfFrom | ConvertTo-Json -Compress)
    $out.shape_sha256 = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash(
      [Text.Encoding]::UTF8.GetBytes($shape))).Replace('-', '').Substring(0, 16).ToLower()
    if ($env:RW_EXPECT_SHAPE -and $out.shape_sha256 -ne $env:RW_EXPECT_SHAPE) { $out.reasons += 'rule conditions or exceptions changed' }
  }
  if (-not $c) { $out.reasons += 'connector missing' } elseif (-not $c.Enabled) { $out.reasons += 'connector disabled' }
  $out.connector_enabled = [bool]($c -and $c.Enabled)
  if ($out.reasons.Count -eq 0) { $out.status = 'ok' }
  Disconnect-ExchangeOnline -Confirm:$false | Out-Null
} catch {
  $out.reasons += "watch failed: $($_.Exception.Message.Substring(0, [Math]::Min(200, $_.Exception.Message.Length)))"
}
Emit
