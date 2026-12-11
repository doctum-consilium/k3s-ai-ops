"""Périmètre de lecture : quels namespaces, et où les logs sont lisibles.

Les logs d'applications contiennent des données sensibles : ils ne sont lisibles
que dans une liste explicite, vide par défaut.
"""

from dataclasses import dataclass

from ..errors import LogsNotAllowedError, NamespaceNotAllowedError


@dataclass(frozen=True)
class ReadScope:
    read: frozenset[str] = frozenset()  # vide = tous
    deny: frozenset[str] = frozenset()
    logs: frozenset[str] = frozenset()

    def readable(self, namespace: str) -> bool:
        if namespace in self.deny:
            return False
        return not self.read or namespace in self.read

    def logs_readable(self, namespace: str) -> bool:
        return namespace in self.logs and self.readable(namespace)

    def check_read(self, namespace: str) -> None:
        if not self.readable(namespace):
            raise NamespaceNotAllowedError(
                f"Lecture refusée dans « {namespace} » : namespace hors du périmètre "
                "(READ_NAMESPACES, DENY_NAMESPACES)."
            )

    def check_logs(self, namespace: str) -> None:
        self.check_read(namespace)
        if namespace not in self.logs:
            opened = ", ".join(sorted(n for n in self.logs if self.readable(n))) or "aucun"
            raise LogsNotAllowedError(
                f"Logs refusés dans « {namespace} ». Namespaces dont les logs sont "
                f"ouverts (LOG_NAMESPACES) : {opened}."
            )
