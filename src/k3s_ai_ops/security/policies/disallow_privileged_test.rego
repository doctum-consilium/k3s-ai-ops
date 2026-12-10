package k8sdisallowprivileged

pod(sc) = {"review": {"object": {"spec": {"containers": [{"name": "web", "securityContext": sc}]}}}}

test_privileged_refused {
	count(violation) == 1 with input as pod({"privileged": true})
}

test_unprivileged_accepted {
	count(violation) == 0 with input as pod({"privileged": false})
}

test_no_security_context_accepted {
	count(violation) == 0 with input as {"review": {"object": {"spec": {"containers": [{"name": "web"}]}}}}
}

test_init_container_checked {
	count(violation) == 1 with input as {"review": {"object": {"spec": {
		"containers": [{"name": "web"}],
		"initContainers": [{"name": "init", "securityContext": {"privileged": true}}],
	}}}}
}
