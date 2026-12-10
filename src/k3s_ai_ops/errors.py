"""Erreurs métier. Chacune porte un code stable, repris dans le journal d'audit."""


class OpsError(Exception):
    code = "erreur"


class ToolNotAllowedError(OpsError):
    """L'outil demandé n'est pas dans la liste blanche, ou pas au bon niveau."""

    code = "outil_refuse"


class NamespaceNotAllowedError(OpsError):
    """Écriture demandée dans un namespace non ouvert à l'écriture."""

    code = "namespace_refuse"


class ConfirmationError(OpsError):
    """Jeton de confirmation inconnu, expiré ou déjà utilisé."""

    code = "confirmation_refusee"


class InvalidRequestError(OpsError):
    """Arguments invalides ou action incohérente avec l'état du cluster."""

    code = "demande_invalide"


class NotFoundError(OpsError):
    code = "introuvable"
