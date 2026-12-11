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


class LogsNotAllowedError(OpsError):
    """Logs demandés dans un namespace absent de LOG_NAMESPACES."""

    code = "logs_refuses"


class RateLimitedError(OpsError):
    """Trop d'appels d'outils pour ce client."""

    code = "debit_depasse"


class BusyError(OpsError):
    """Trop d'appels simultanés vers l'API Kubernetes."""

    code = "serveur_occupe"


class ApiUnavailableError(OpsError):
    """L'API Kubernetes n'a pas répondu dans le délai."""

    code = "api_indisponible"
