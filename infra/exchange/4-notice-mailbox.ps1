# Only for NOTICE_TRANSPORT=graph. The default, smtp, sends notices over the
# gateway's relay and needs none of this.
#
# Let the gateway send its "Your email was not sent" notices as ONE shared
# mailbox, and nothing else. Exchange RBAC for Applications scopes the
# gateway identity's Application Mail.Send to that mailbox. No Microsoft Graph
# permission is granted in Entra ID: a tenant-wide Mail.Send grant would let the
# identity send as anyone, and Exchange can't narrow it.
#
# Run in Exchange Online PowerShell (Connect-ExchangeOnline) as a member of
# Organization Management. Values come from `azd env get-values`:
#   -AppId    GATEWAY_IDENTITY_CLIENT_ID     (the managed identity's application/client ID)
#   -ObjectId GATEWAY_IDENTITY_PRINCIPAL_ID  (its service principal object ID)
# Then: azd env set NOTICE_FROM <mailbox>; azd env set NOTICE_TRANSPORT graph; azd provision. Until the
# permission works, the gateway keeps returning mail by NDR (550) and logs why.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$NoticeMailbox,   # compliance@<your-domain>
    [Parameter(Mandatory)][string]$AppId,
    [Parameter(Mandatory)][string]$ObjectId,
    [string]$Name = 'context-mail-gateway'
)
$ErrorActionPreference = 'Stop'
$scope = "$Name notice mailbox"

# 1. The shared mailbox the notices come from. A shared mailbox needs no licence.
if (-not (Get-Mailbox -Identity $NoticeMailbox -ErrorAction SilentlyContinue)) {
    New-Mailbox -Shared -Name 'Compliance notices' -DisplayName 'Compliance notices' -PrimarySmtpAddress $NoticeMailbox
}

# 2. Exchange's pointer to the managed identity's service principal.
if (-not (Get-ServicePrincipal -Identity $AppId -ErrorAction SilentlyContinue)) {
    New-ServicePrincipal -AppId $AppId -ObjectId $ObjectId -DisplayName $Name
}

# 3. A scope that contains only that mailbox.
if (-not (Get-ManagementScope -Identity $scope -ErrorAction SilentlyContinue)) {
    New-ManagementScope -Name $scope -RecipientRestrictionFilter "PrimarySmtpAddress -eq '$NoticeMailbox'"
}

# 4. Application Mail.Send, limited to that scope.
New-ManagementRoleAssignment -Name "$Name Mail.Send" -Role 'Application Mail.Send' -App $AppId -CustomResourceScope $scope

# 5. Check: InScope True for the mailbox. Changes reach Graph after 30 minutes to 2 hours.
Test-ServicePrincipalAuthorization -Identity $AppId -Resource $NoticeMailbox | Format-Table RoleName, GrantedPermissions, AllowedResourceScope, InScope
