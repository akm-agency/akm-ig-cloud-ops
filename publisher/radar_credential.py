"""Git helper for the one HTTPS Radar remote on an ephemeral hosted runner."""
import os
import sys


def fill(action, lines, token):
    attrs = dict(line.rstrip("\n").split("=",1) for line in lines if "=" in line)
    if (action == "get" and attrs.get("protocol") == "https" and attrs.get("host") == "github.com"
            and attrs.get("path") == "akm-agency/akm-ig-radar.git" and token
            and not any(c.isspace() for c in token)):
        return "username=x-access-token\npassword=" + token + "\n\n"
    return ""


if __name__ == "__main__":
    sys.stdout.write(fill(sys.argv[1],sys.stdin,os.environ.get("AKM_RADAR_REPO_CREDENTIAL")))
