#!/bin/sh
# Runs as root from sshd AuthorizedKeysCommand, without caller arguments.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
/opt/agent-compass-vm/egress-check
cat /etc/agent-compass-vm/delegate.authorized
