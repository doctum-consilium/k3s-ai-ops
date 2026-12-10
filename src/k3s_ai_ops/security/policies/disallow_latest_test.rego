package k8sdisallowlatest

pod(image) = {"review": {"object": {"spec": {"containers": [{"name": "web", "image": image}]}}}}

test_latest_refused {
	count(violation) == 1 with input as pod("nginx:latest")
}

test_no_tag_refused {
	count(violation) == 1 with input as pod("nginx")
}

test_registry_port_without_tag_refused {
	count(violation) == 1 with input as pod("registry.local:5000/team/nginx")
}

test_pinned_tag_accepted {
	count(violation) == 0 with input as pod("nginx:1.27.3")
}

test_digest_accepted {
	count(violation) == 0 with input as pod("nginx@sha256:0123456789abcdef")
}
