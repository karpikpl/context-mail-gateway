# Inbound connector for mail coming back from the gateway, as Microsoft
# documents it for an email add-on service ("Integrate Exchange Online with an
# email add-on service", step 4). It accepts only a TLS session that presents
# a certificate for <gateway-host>, and that name must be an accepted domain
# in the tenant.
#
# No -SenderIPAddresses. The inbound connector FAQ says for this scenario:
# don't use it; only a unique certificate domain from the service is allowed.
# The gateway's fixed egress IP is used by the transport rule's loop guard
# instead (3-transport-rule.ps1).
#
# An OnPremises inbound connector can be created disabled, with a warning to
# contact Support; enabling it then needs Microsoft Support and a business
# justification (same FAQ).
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)] [string]$GatewayHost,   # <gateway-host>, the name on the gateway's CA certificate
    [string]$Name = 'From compliance gateway'
)
$ErrorActionPreference = 'Stop'
if (Get-InboundConnector -Identity $Name -ErrorAction SilentlyContinue) { throw "Connector '$Name' already exists" }
if ($PSCmdlet.ShouldProcess($Name, 'Create disabled, certificate-based inbound connector')) {
    New-InboundConnector -Name $Name `
        -ConnectorType OnPremises `
        -SenderDomains '*' `
        -Enabled $false `
        -RequireTls $true `
        -RestrictDomainsToCertificate $true `
        -TlsSenderCertificateName $GatewayHost `
        -CloudServicesMailEnabled $true
}
