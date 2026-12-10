package k8sdisallowprivileged

violation[{"msg": msg}] {
	c := containers[_]
	c.securityContext.privileged == true
	msg := sprintf("Conteneur privilégié interdit : %v", [c.name])
}

containers[c] {
	c := input.review.object.spec.containers[_]
}

containers[c] {
	c := input.review.object.spec.initContainers[_]
}
