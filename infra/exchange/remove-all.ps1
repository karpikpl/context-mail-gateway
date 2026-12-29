# Undo everything the setup scripts made. Rule first, so no mail is
# routed to a connector that is about to disappear.
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Rule = 'Field mail to compliance gateway',
    [string]$Outbound = 'To compliance gateway',
    [string]$Inbound = 'From compliance gateway',
    [string]$Name = 'context-mail-gateway'   # as in 4-notice-mailbox.ps1; the mailbox itself is kept
)
$ErrorActionPreference = 'Stop'
if (Get-TransportRule -Identity $Rule -ErrorAction SilentlyContinue) { Remove-TransportRule -Identity $Rule -Confirm:$false }
if (Get-OutboundConnector -Identity $Outbound -ErrorAction SilentlyContinue) { Remove-OutboundConnector -Identity $Outbound -Confirm:$false }
if (Get-InboundConnector -Identity $Inbound -ErrorAction SilentlyContinue) { Remove-InboundConnector -Identity $Inbound -Confirm:$false }
$assignment = "$Name Mail.Send"
if (Get-ManagementRoleAssignment -Identity $assignment -ErrorAction SilentlyContinue) { Remove-ManagementRoleAssignment -Identity $assignment -Confirm:$false }
if (Get-ManagementScope -Identity "$Name notice mailbox" -ErrorAction SilentlyContinue) { Remove-ManagementScope -Identity "$Name notice mailbox" -Confirm:$false }
if (Get-ServicePrincipal -Identity $Name -ErrorAction SilentlyContinue) { Remove-ServicePrincipal -Identity $Name -Confirm:$false }
