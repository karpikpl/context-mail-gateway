# Outbound connector to the gateway. Used only when a transport rule says so,
# so creating it changes no mail flow by itself. Created disabled.
# Run after Connect-ExchangeOnline as an Exchange administrator.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)] [string]$GatewayHost,   # <gateway-host>, the name on the gateway's certificate
    [string]$Name = 'To compliance gateway'
)
$ErrorActionPreference = 'Stop'
if (Get-OutboundConnector -Identity $Name -ErrorAction SilentlyContinue) { throw "Connector '$Name' already exists" }
if ($PSCmdlet.ShouldProcess($Name, 'Create disabled, rule-scoped outbound connector')) {
    New-OutboundConnector -Name $Name `
        -ConnectorType OnPremises `
        -Enabled $false `
        -IsTransportRuleScoped $true `
        -UseMXRecord $false `
        -SmartHosts $GatewayHost `
        -TlsSettings DomainValidation `
        -TlsDomain $GatewayHost `
        -CloudServicesMailEnabled $true
}
