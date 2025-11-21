#!/bin/bash
# Налаштування
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}")" &> /dev/null && pwd )"

ENV_FILE="$SCRIPT_DIR/.env"

if [ -f "$ENV_FILE" ]; then
    source "$ENV_FILE"

else
    echo "Error: .env file not found at $ENV_FILE" >> "$HOME/net_monitor.log"
    exit 1
fi

if [ -z "$WEBHOOK_URL" ] || [ -z "$API_KEY" ]; then
    echo "Error: WEBHOOK_URL or API_KEY is missing in .env" >> "$HOME/net_monitor.log"
    exit 1
fi

# path to file
LOG_FILE="$HOME/net_monitor.log"
STATE_FILE="$HOME/net_outage_start.txt"
# function for write in local log
log_local() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" >> "$LOG_FILE"
}
# func for sendind 
send_to_google() {
    local status="$1"
    local message="$2"
    local json_data="{\"api_key\": \"$API_KEY\", \"status\": \"$status\", \"message\": \"$message\"}"
    # send
    curl -s -L -H "Content-Type: application/json" -d "$json_data" "$WEBHOOK_URL" > /dev/null
}
# script execution
log_local "Script execution check initiated"
# ping check
if ping -c 1 -W 2 $Target &> /dev/null; then
    # check internet outages
    if [ -f "$STATE_FILE" ]; then 
        # check time
        DOWN_TIME=$(cat "$STATE_FILE")
        
        log_local "Internet RESTORED. Was down since: $DOWN_TIME"
        # send google recover state
        send_to_google "RECOVERED" "Internet restored. Was offline since: $DOWN_TIME"
        # delete file 
        rm "$STATE_FILE"
    else
        # default state
        log_local "Internet is Online"
        # send google online state
        send_to_google "ONLINE" "Network is reachable"
    fi

else
    # offline
    log_local "Ping failed. Internet is OFFLINE"
    
    if [ ! -f "$STATE_FILE" ]; then

        NOW=$(date '+%Y-%m-%d %H:%M:%S')
        echo "$NOW" > "$STATE_FILE"
        log_local "Outage detected for the first time. Timestamp saved: $NOW"
    else
       log_local "Still offline... Waiting for recovery."
    fi
fi