"""Fail when a class in core/domain is used only by services and the app.

A domain class earns its place when other domain code, a port or an adapter uses it. One that
only a service and the app touch is likely a technical vehicle, such as an operation's input or a
read shape, and belongs next to the service (the python skill). A domain class that is a real
concept but only services call, such as an error or a rule holder, goes in ALLOWED with a reason.
"""

import ast
import re
import sys
from pathlib import Path

ROOT: Path = Path("src/taskmill_client")
DOMAIN: Path = ROOT / "core" / "domain"
# Layers whose use makes a domain class a real concept.
LOWER_LAYERS: list[Path] = [DOMAIN, ROOT / "core" / "port", ROOT / "infra"]
UPPER_LAYERS: list[Path] = [ROOT / "core" / "service", ROOT / "app"]

ALLOWED: dict[str, str] = {
    "InvalidInputError": "domain error, raised by services",
    "NotFoundError": "domain error, raised by services",
    "RuleViolationError": "domain error, raised by services",
    "UnauthorizedError": "domain error, raised by services",
    "AgentStatus": "wire value of AgentManifest",
    "GithubApp": "an agent role's GitHub App, kept in the domain so the client imports no service",
    "CurrentTurn": "the turn a worker serves, read by the server's agent view",
}


class DomainClassCheck:
    def domain_classes(self) -> dict[str, Path]:
        classes: dict[str, Path] = {}
        for file in sorted(DOMAIN.rglob("*.py")):
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.ClassDef):
                    classes[node.name] = file
        return classes

    def used_in(self, name: str, defined_in: Path, layers: list[Path]) -> bool:
        pattern: re.Pattern[str] = re.compile(rf"\b{name}\b")
        for layer in layers:
            for file in layer.rglob("*.py"):
                text: str = file.read_text()
                if file == defined_in:
                    text = re.sub(rf"class {name}\b", "", text)
                if pattern.search(text):
                    return True
        return False

    def offenders(self) -> list[str]:
        found: list[str] = []
        for name, file in self.domain_classes().items():
            if name in ALLOWED or self.used_in(name, file, LOWER_LAYERS):
                continue
            if self.used_in(name, file, UPPER_LAYERS):
                found.append(f"{name} ({file})")
        return found


def main() -> None:
    offenders: list[str] = DomainClassCheck().offenders()
    if offenders:
        print("Domain classes used only by services and the app (move them next to the service,")
        print("or add them to ALLOWED in scripts/check_domain_classes.py with a reason):")
        for offender in offenders:
            print(f"  {offender}")
        sys.exit(1)


if __name__ == "__main__":
    main()
