# Who may use https://<this computer>:8443/bridge/ and /ha/: this computer and the Echo. Everyone else gets 403.
allow 127.0.0.1;
allow @ECHO_HOST_IP@;
allow @ECHO_IP@;
deny all;
