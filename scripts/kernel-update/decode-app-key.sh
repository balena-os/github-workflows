#!/usr/bin/env bash
# Writes the GitHub App private key to GITHUB_OUTPUT as "private-key".
# The secret in SECRET_VALUE is raw PEM or base64 encoded PEM.
set -euo pipefail

if [[ -z "${SECRET_VALUE}" ]]; then
    echo "::error::The GitHub App private key secret is not set"
    exit 1
fi

# A PEM header means the secret is not base64 encoded.
if [[ "${SECRET_VALUE}" == *"-----BEGIN"* ]]; then
    echo "Detected an unencoded private key, skipping the base64 decode"
    private_key="${SECRET_VALUE}"
else
    if ! private_key=$(base64 -d <<<"${SECRET_VALUE}"); then
        echo "::error::Failed to base64 decode the private key. Verify that the secret is valid base64."
        exit 1
    fi
    while IFS= read -r line; do
        if [[ -n "${line}" ]]; then
            echo "::add-mask::${line}"
        fi
    done <<<"${private_key}"
fi

if [[ "${private_key}" != *"-----BEGIN"* ]]; then
    echo "::error::The key has no -----BEGIN header, so it is no PEM key. Check the secret encoding."
    exit 1
fi

# A random delimiter stops a secret closing the block.
delimiter="pk_$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
{
    echo "private-key<<${delimiter}"
    echo "${private_key}"
    echo "${delimiter}"
} >>"${GITHUB_OUTPUT}"
