#!/usr/bin/env bash
# Unica Upgrade Assistant - read-only environment collector (Linux/Unix)
#
# What it does : reads OS, JDK, app server and JDBC driver details and merges
#                them with facts you enter in inventory.conf.
# What it never does : write to Unica, connect to databases, read passwords.
# Output : inventory.json (review it before sharing with anyone).
#
# Usage: ./collect.sh inventory.conf [output.json]

set -u
CONF="${1:-inventory.conf}"
OUT="${2:-inventory.json}"

if [[ ! -f "$CONF" ]]; then
  echo "ERROR: config file '$CONF' not found. Copy samples/inventory.conf and fill it." >&2
  exit 1
fi

# Read key=value config without executing it (safer than 'source').
get() { grep -E "^$1=" "$CONF" | tail -1 | cut -d= -f2- | sed 's/^ *//;s/ *$//'; }
json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

# Refuse to run if someone put credentials in the config.
if grep -Eiq '^(.*password|.*passwd|.*secret|.*token)=' "$CONF"; then
  echo "ERROR: inventory.conf contains a password/secret/token key. Remove it. This tool never needs credentials." >&2
  exit 1
fi

# --- OS ---
OS_NAME="$(uname -s)"
OS_FAMILY="$(get OS_FAMILY)"; OS_VERSION="$(get OS_VERSION)"
if [[ -z "$OS_FAMILY" && -f /etc/os-release ]]; then
  OS_FAMILY="$(. /etc/os-release && echo "${ID:-}")"; OS_VERSION="$(. /etc/os-release && echo "${VERSION_ID:-}")"
fi
if [[ -z "$OS_FAMILY" && "$OS_NAME" == "AIX" ]]; then
  OS_FAMILY="aix"; OS_VERSION="$(oslevel 2>/dev/null)"
fi

# --- JDK (from configured JAVA_HOME, else PATH) ---
JAVA_HOME_CFG="$(get JAVA_HOME)"
JAVA_BIN="java"
[[ -n "$JAVA_HOME_CFG" && -x "$JAVA_HOME_CFG/bin/java" ]] && JAVA_BIN="$JAVA_HOME_CFG/bin/java"
JDK_VERSION="$("$JAVA_BIN" -version 2>&1 | head -1 | sed -E 's/.*version "([^"]+)".*/\1/')"
[[ -z "$JDK_VERSION" ]] && JDK_VERSION="NOT_DETECTED"

# --- App server ---
AS_TYPE="$(get APP_SERVER_TYPE)"
AS_HOME="$(get APP_SERVER_HOME)"
AS_VERSION="$(get APP_SERVER_VERSION)"
if [[ -z "$AS_VERSION" && "$AS_TYPE" == "tomcat" && -x "$AS_HOME/bin/version.sh" ]]; then
  AS_VERSION="$("$AS_HOME/bin/version.sh" 2>/dev/null | grep -E '^Server number' | awk -F: '{print $2}' | xargs)"
fi
if [[ -z "$AS_VERSION" && "$AS_TYPE" == "websphere" && -x "$AS_HOME/bin/versionInfo.sh" ]]; then
  AS_VERSION="$("$AS_HOME/bin/versionInfo.sh" 2>/dev/null | grep -E '^Version ' | head -1 | awk '{print $2}')"
fi
[[ -z "$AS_VERSION" ]] && AS_VERSION="NOT_DETECTED"

# --- JDBC driver JARs (names only) ---
JDBC_DIR="$(get JDBC_DRIVER_DIR)"
JARS=""
if [[ -n "$JDBC_DIR" && -d "$JDBC_DIR" ]]; then
  JARS="$(ls "$JDBC_DIR" 2>/dev/null | grep -Ei '^(ojdbc|mssql-jdbc|sqljdbc|db2jcc|postgresql).*\.jar$' | tr '\n' ',' | sed 's/,$//')"
fi

# --- Campaign config file presence ---
CAMPAIGN_HOME="$(get CAMPAIGN_HOME)"
CAMPAIGN_CONF_FOUND="false"
[[ -n "$CAMPAIGN_HOME" && -f "$CAMPAIGN_HOME/conf/campaign_configuration.xml" ]] && CAMPAIGN_CONF_FOUND="true"

# --- Helper: comma list -> JSON array ---
to_array() {
  local IFS=','; local out=""; for x in $1; do x="$(echo "$x" | xargs)"; [[ -n "$x" ]] && out="$out\"$(json_escape "$x")\","; done
  echo "[${out%,}]"
}

cat > "$OUT" <<EOF
{
  "schema_version": "1.0",
  "collected_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "customer_ref": "$(json_escape "$(get CUSTOMER_REF)")",
  "environment": "$(json_escape "$(get ENVIRONMENT)")",
  "target_version": "$(json_escape "$(get TARGET_VERSION)")",
  "source_version": "$(json_escape "$(get SOURCE_VERSION)")",
  "products": $(to_array "$(get PRODUCTS)"),
  "deployment_target": "$(json_escape "$(get DEPLOYMENT_TARGET)")",
  "journey_version": "$(json_escape "$(get JOURNEY_VERSION)")",
  "os": {"family": "$(json_escape "$OS_FAMILY")", "version": "$(json_escape "$OS_VERSION")"},
  "jdk": {"version": "$(json_escape "$JDK_VERSION")"},
  "app_server": {"type": "$(json_escape "$AS_TYPE")", "version": "$(json_escape "$AS_VERSION")", "port": "$(json_escape "$(get APP_SERVER_PORT)")"},
  "db": {"type": "$(json_escape "$(get DB_TYPE)")", "version": "$(json_escape "$(get DB_VERSION)")", "host": "$(json_escape "$(get DB_HOST)")", "port": "$(json_escape "$(get DB_PORT)")", "name": "$(json_escape "$(get DB_NAME)")", "user": "$(json_escape "$(get DB_USER)")", "schema": "$(json_escape "$(get DB_SCHEMA)")"},
  "automation": "$(json_escape "$(get AUTOMATION)")",
  "install_mode": "$(json_escape "$(get INSTALL_MODE)")",
  "upgrade_method": "$(json_escape "$(get UPGRADE_METHOD)")",
  "base_url": "$(json_escape "$(get BASE_URL)")",
  "domain": "$(json_escape "$(get DOMAIN)")",
  "jdbc_driver_jars": $(to_array "$JARS"),
  "campaign_home_set": $([[ -n "$CAMPAIGN_HOME" ]] && echo true || echo false),
  "campaign_configuration_xml_found": $CAMPAIGN_CONF_FOUND,
  "paths": {
    "PLATFORM_HOME": "$(json_escape "$(get PLATFORM_HOME)")", "CAMPAIGN_HOME": "$(json_escape "$CAMPAIGN_HOME")",
    "INTERACT_HOME": "$(json_escape "$(get INTERACT_HOME)")", "INTERACTDT_HOME": "$(json_escape "$(get INTERACTDT_HOME)")",
    "JOURNEY_HOME": "$(json_escape "$(get JOURNEY_HOME)")", "PLAN_HOME": "$(json_escape "$(get PLAN_HOME)")",
    "OFFER_HOME": "$(json_escape "$(get OFFER_HOME)")", "INSTALLER_DIR": "$(json_escape "$(get INSTALLER_DIR)")", "APP_SERVER_HOME": "$(json_escape "$(get APP_SERVER_HOME)")", "JAVA_HOME": "$(json_escape "$(get JAVA_HOME)")",
    "HELM_RELEASE": "$(json_escape "$(get HELM_RELEASE)")", "HELM_CHART": "$(json_escape "$(get HELM_CHART)")", "HELM_VALUES": "$(json_escape "$(get HELM_VALUES)")"
  },
  "manual_db_setup": $([[ "$(get MANUAL_DB_SETUP)" == "true" ]] && echo true || echo false),
  "partitions": $(to_array "$(get PARTITIONS)"),
  "listener_clustered": $([[ "$(get LISTENER_CLUSTERED)" == "true" ]] && echo true || echo false),
  "features_in_use": $(to_array "$(get FEATURES_IN_USE)"),
  "integrations": $(to_array "$(get INTEGRATIONS)"),
  "gates": {
    "backup_done": $([[ "$(get GATE_BACKUP_DONE)" == "true" ]] && echo true || echo false),
    "config_exported": $([[ "$(get GATE_CONFIG_EXPORTED)" == "true" ]] && echo true || echo false),
    "preupgrade_tool_clean": $([[ "$(get GATE_PREUPGRADE_CLEAN)" == "true" ]] && echo true || echo false),
    "licenses_ready": $([[ "$(get GATE_LICENSES_READY)" == "true" ]] && echo true || echo false),
    "qa_rehearsal_planned": $([[ "$(get GATE_QA_REHEARSAL_PLANNED)" == "true" ]] && echo true || echo false)
  }
}
EOF

echo "Wrote $OUT. Review it before sharing. It contains no credentials or customer data."
