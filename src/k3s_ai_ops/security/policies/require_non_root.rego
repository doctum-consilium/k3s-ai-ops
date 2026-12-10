package k8srequirenonroot

violation[{"msg": msg}] {
	c := input.review.object.spec.containers[_]
	not non_root(c)
	msg := sprintf("Le conteneur %v doit tourner sans root (runAsNonRoot ou runAsUser > 0)", [c.name])
}

non_root(c) {
	c.securityContext.runAsNonRoot == true
}

non_root(c) {
	c.securityContext.runAsUser > 0
}

non_root(_) {
	input.review.object.spec.securityContext.runAsNonRoot == true
}

non_root(_) {
	input.review.object.spec.securityContext.runAsUser > 0
}
