# The rule that sends field mail to the gateway.
#
# Scope: members of one group, mail to outside recipients only.
# Loop guard: the only exception is the gateway's fixed egress IP.
#
# Do not add "header X-Gateway-Check exists" as a second exception. A user can
# set that header through Microsoft Graph, and rule exceptions are OR, so one
# faked header would skip the gateway. We tested this in a test tenant.
#
# Fail closed: -RuleErrorAction Defer. The default, Ignore, means that if
# Exchange can't process the rule, the message goes out as if the rule didn't
# exist: unchecked. Defer makes Exchange hold the message and try the rule again.
#
# Starts in audit mode (-Mode Audit): the rule matches and logs but routes
# nothing. Check message trace, then switch to -Mode Enforce.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)] [string]$Group,         # <field-group>, for example the sales field team
    [Parameter(Mandatory)] [string[]]$GatewayIp,   # <gateway-ip>; in two regions, both NAT IPs
    [string]$Connector = 'To compliance gateway',
    [string]$Name = 'Field mail to compliance gateway',
    [ValidateSet('Audit', 'Enforce')] [string]$Mode = 'Audit'
)
$ErrorActionPreference = 'Stop'
if (Get-TransportRule -Identity $Name -ErrorAction SilentlyContinue) { throw "Rule '$Name' already exists" }
if ($PSCmdlet.ShouldProcess($Name, "Create transport rule in $Mode mode")) {
    New-TransportRule -Name $Name `
        -Priority 0 `
        -FromMemberOf $Group `
        -SentToScope NotInOrganization `
        -RouteMessageOutboundConnector $Connector `
        -ExceptIfSenderIpRanges $GatewayIp `
        -StopRuleProcessing $true `
        -RuleErrorAction Defer `
        -Mode $Mode
}
