"""Running a session's tools in its own sandbox (docs/adr/0013-run-commands-in-a-sandbox-pod.md).

protocol   the messages between hare-core and a sandbox
client     hare-core's side: an Executor that has the sandbox run the tools
manager    a sandbox for each session: started, reused, deleted
pods       the Kubernetes API, as far as sandboxes need it
template   a sandbox's Pod
runner     the sandbox's side: `hare-sandbox`
probe      how the runner knows the network rules are in force
"""
