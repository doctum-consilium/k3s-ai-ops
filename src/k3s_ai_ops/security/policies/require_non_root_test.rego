package k8srequirenonroot

test_nothing_set_refused {
	count(violation) == 1 with input as {"review": {"object": {"spec": {"containers": [{"name": "web"}]}}}}
}

test_explicit_root_refused {
	count(violation) == 1 with input as {"review": {"object": {"spec": {"containers": [{"name": "web", "securityContext": {"runAsUser": 0}}]}}}}
}

test_container_non_root_accepted {
	count(violation) == 0 with input as {"review": {"object": {"spec": {"containers": [{"name": "web", "securityContext": {"runAsNonRoot": true}}]}}}}
}

test_container_uid_accepted {
	count(violation) == 0 with input as {"review": {"object": {"spec": {"containers": [{"name": "web", "securityContext": {"runAsUser": 1000}}]}}}}
}

test_pod_level_accepted {
	count(violation) == 0 with input as {"review": {"object": {"spec": {
		"securityContext": {"runAsNonRoot": true},
		"containers": [{"name": "web"}],
	}}}}
}
