import requests


def minecraft_release():
    response = requests.get(
        "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json", timeout=30
    )
    response.raise_for_status()
    return response.json().get("latest", {}).get("release")


def compatibility_update_plan(current_minecraft: str, current_forge: str):
    latest = minecraft_release()
    if latest == current_minecraft:
        return {"latest": latest, "action": "none", "reason": "Minecraft is current."}
    return {
        "latest": latest,
        "action": "notify",
        "reason": "A new Minecraft release exists; update only after confirming that the Barkly modpack and Forge support it.",
    }
