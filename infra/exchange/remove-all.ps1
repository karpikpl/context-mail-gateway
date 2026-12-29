# Undo everything the three setup scripts made. Rule first, so no mail is
# routed to a connector that is about to disappear.
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Rule = 'Field mail to compliance gateway',
    [string]$Outbound = 'To compliance gateway',
    [string]$Inbound = 'From compliance gateway'
)
$ErrorActionPreference = 'Stop'
if (Get-TransportRule -Identity $Rule -ErrorAction SilentlyContinue) { Remove-TransportRule -Identity $Rule -Confirm:$false }
if (Get-OutboundConnector -Identity $Outbound -ErrorAction SilentlyContinue) { Remove-OutboundConnector -Identity $Outbound -Confirm:$false }
if (Get-InboundConnector -Identity $Inbound -ErrorAction SilentlyContinue) { Remove-InboundConnector -Identity $Inbound -Confirm:$false }
