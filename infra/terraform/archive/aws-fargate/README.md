# Archived Fargate scaffold — do not deploy

This early learning scaffold is retained for project history. It uses dummy
provider credentials, lacks Kafka and the strategy engine, references Compose
hostnames without ECS discovery, and permits a port the applications do not use.
It is excluded from the active Make and CI Terraform checks.

Its successor, [aws-managed-msk](../aws-managed-msk/README.md), is archived too:
it was built around MSK, which the multicast feed replaced.
