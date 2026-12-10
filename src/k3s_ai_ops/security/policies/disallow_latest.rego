package k8sdisallowlatest

violation[{"msg": msg}] {
	c := containers[_]
	floating(c.image)
	msg := sprintf("Image non épinglée interdite : %v (conteneur %v)", [c.image, c.name])
}

# Une empreinte sha256 épingle toujours l'image.
floating(image) {
	not contains(image, "@")
	endswith(image, ":latest")
}

# Pas de tag du tout : Kubernetes prend « latest ».
floating(image) {
	not contains(image, "@")
	parts := split(image, "/")
	not contains(parts[count(parts) - 1], ":")
}

containers[c] {
	c := input.review.object.spec.containers[_]
}

containers[c] {
	c := input.review.object.spec.initContainers[_]
}
