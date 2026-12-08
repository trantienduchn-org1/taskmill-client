import asyncio
import logging
import os
from pathlib import Path

from taskmill_client.core.domain.harness import AgentManifest, RegisterKeyResult
from taskmill_client.core.port.manager_control_plane import ManagerControlPlane
from taskmill_client.pkg.key_pair import KeyPair, stage_pem_0600

logger = logging.getLogger(__name__)


async def register_new_local_key(
    control_plane: ManagerControlPlane, actor_id: int, key_file: Path, rotate: bool
) -> RegisterKeyResult:
    """Generate a key pair, register its public half (M3), and only then put the private half at
    `key_file`. If M3 fails, nothing is left behind and an existing key file is untouched."""
    pair: KeyPair = await asyncio.to_thread(KeyPair.generate)
    staged: Path = await asyncio.to_thread(stage_pem_0600, key_file, pair.private_pem)
    try:
        result: RegisterKeyResult = await control_plane.register_key(
            actor_id, pair.public_pem, rotate=rotate
        )
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    os.replace(staged, key_file)
    return result


async def key_is_usable(m: AgentManifest, key_file: Path) -> bool:
    """True if the private key exists, loads, and is an active key of the agent."""
    if not key_file.exists():
        logger.warning("Private key for agent %s missing at %s", m.username, key_file)
        return False
    try:
        priv_pem = await asyncio.to_thread(key_file.read_text)
        fingerprint = await asyncio.to_thread(KeyPair.fingerprint_of_private, priv_pem)
    except Exception as e:
        logger.error("Invalid key file for agent %s at %s: %s", m.username, key_file, e)
        return False
    if fingerprint not in m.active_key_fingerprints:
        logger.warning(
            "Key fingerprint for %s (%s) revoked on server; stopping worker",
            m.username,
            fingerprint[:16],
        )
        return False
    return True
