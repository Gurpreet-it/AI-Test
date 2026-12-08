<#
Unica Upgrade Agent - read-only environment collector (Windows)
Produces the same inventory.json as collect.sh. Reads OS, JDK, app server and
JDBC drivers; merges facts from inventory.conf. Never reads passwords or
connects to databases.

Usage: powershell -ExecutionPolicy Bypass -File collect.ps1 -Conf inventory.conf -Out inventory.json
#>
param([string]$Conf = "inventory.conf", [string]$Out = "inventory.json")
$ErrorActionPreference = "Stop"
if (-not (Test-Path $Conf)) { Write-Error "config file '$Conf' not found. Copy samples\inventory.conf and fill it."; exit 1 }
$lines = Get-Content $Conf | Where-Object { $_ -match '^\s*[A-Za-z_]+\s*=' }
if ($lines | Where-Object { $_ -match '^(.*password|.*passwd|.*secret|.*token)\s*=' }) {
  Write-Error "inventory.conf contains a password/secret/token key. Remove it. This tool never needs credentials."; exit 1 }
$cfg = @{}
foreach ($l in $lines) { $k, $v = $l -split '=', 2; $cfg[$k.Trim()] = $v.Trim() }
function Get($k) { if ($cfg.ContainsKey($k)) { $cfg[$k] } else { "" } }
function Arr($s) { @($s -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" }) }
function Bool($k) { (Get $k).ToLower() -eq "true" }

# OS
$os = Get-CimInstance Win32_OperatingSystem
$osFamily = if (Get OS_FAMILY) { Get OS_FAMILY } else { "windows" }
$osVersion = if (Get OS_VERSION) { Get OS_VERSION } else { "$($os.Caption) $($os.Version)" }

# JDK
$javaHome = Get JAVA_HOME
$java = if ($javaHome -and (Test-Path "$javaHome\bin\java.exe")) { "$javaHome\bin\java.exe" } else { (Get-Command java -ErrorAction SilentlyContinue).Source }
$jdk = "NOT_DETECTED"
if ($java) { $v = (& $java -version 2>&1 | Select-Object -First 1); if ($v -match '"([^"]+)"') { $jdk = $Matches[1] } }

# App server
$asType = (Get APP_SERVER_TYPE).ToLower(); $asVersion = Get APP_SERVER_VERSION
$asHome = Get APP_SERVER_HOME
if (-not $asVersion -and $asType -eq "tomcat" -and (Test-Path "$asHome\lib\catalina.jar")) {
  try { $vi = & $java -cp "$asHome\lib\catalina.jar" org.apache.catalina.util.ServerInfo 2>$null | Select-String "Server number"; if ($vi -match '([0-9.]+)') { $asVersion = $Matches[1] } } catch {}
}

# JDBC jars
$jdbcDir = Get JDBC_DRIVER_DIR; $jars = @()
if ($jdbcDir -and (Test-Path $jdbcDir)) { $jars = @(Get-ChildItem $jdbcDir -Filter *.jar | Where-Object { $_.Name -match '^(ojdbc|mssql-jdbc|sqljdbc|db2jcc|postgresql|mariadb)' } | ForEach-Object Name) }

$campHome = Get CAMPAIGN_HOME
$campConf = ($campHome -and (Test-Path "$campHome\conf\campaign_configuration.xml"))

$inv = [ordered]@{
  schema_version = "1.0"; collected_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  customer_ref = Get CUSTOMER_REF; environment = Get ENVIRONMENT
  target_version = Get TARGET_VERSION; source_version = Get SOURCE_VERSION
  products = Arr (Get PRODUCTS); deployment_target = Get DEPLOYMENT_TARGET; journey_version = Get JOURNEY_VERSION
  os = @{ family = $osFamily; version = $osVersion }
  jdk = @{ version = $jdk }
  app_server = @{ type = $asType; version = $asVersion; port = Get APP_SERVER_PORT }
  db = @{ type = (Get DB_TYPE).ToLower(); version = Get DB_VERSION; host = Get DB_HOST; port = Get DB_PORT; name = Get DB_NAME; user = Get DB_USER; schema = Get DB_SCHEMA }
  automation = Get AUTOMATION; install_mode = Get INSTALL_MODE; upgrade_method = Get UPGRADE_METHOD; base_url = Get BASE_URL; domain = Get DOMAIN
  jdbc_driver_jars = $jars
  campaign_home_set = [bool]$campHome; campaign_configuration_xml_found = $campConf
  paths = @{ PLATFORM_HOME = Get PLATFORM_HOME; CAMPAIGN_HOME = $campHome; INTERACT_HOME = Get INTERACT_HOME; INTERACTDT_HOME = Get INTERACTDT_HOME
             JOURNEY_HOME = Get JOURNEY_HOME; PLAN_HOME = Get PLAN_HOME; OFFER_HOME = Get OFFER_HOME; INSTALLER_DIR = Get INSTALLER_DIR; APP_SERVER_HOME = Get APP_SERVER_HOME; JAVA_HOME = Get JAVA_HOME
             HELM_RELEASE = Get HELM_RELEASE; HELM_CHART = Get HELM_CHART; HELM_VALUES = Get HELM_VALUES }
  manual_db_setup = Bool MANUAL_DB_SETUP
  partitions = Arr (Get PARTITIONS); listener_clustered = Bool LISTENER_CLUSTERED
  features_in_use = Arr (Get FEATURES_IN_USE); integrations = Arr (Get INTEGRATIONS)
  gates = @{ backup_done = Bool GATE_BACKUP_DONE; config_exported = Bool GATE_CONFIG_EXPORTED; preupgrade_tool_clean = Bool GATE_PREUPGRADE_CLEAN
             licenses_ready = Bool GATE_LICENSES_READY; qa_rehearsal_planned = Bool GATE_QA_REHEARSAL_PLANNED }
}
$inv | ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 $Out
Write-Host "Wrote $Out. Review it before sharing. It contains no credentials or customer data."
