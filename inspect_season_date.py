import asyncio

from metacritic.client import MetacriticClient


def find_date_fields(
    value,
    path="root",
):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"

            key_lower = key.lower()

            if (
                "date" in key_lower
                or "premiere" in key_lower
                or "release" in key_lower
            ):
                if isinstance(
                    child,
                    (str, int, float, type(None)),
                ):
                    print(
                        f"{child_path}: {child}"
                    )

            find_date_fields(
                child,
                child_path,
            )

    elif isinstance(value, list):
        for index, child in enumerate(value):
            find_date_fields(
                child,
                f"{path}[{index}]",
            )


async def main():
    mc = MetacriticClient()

    try:
        data = await mc.get_season_page(
            "carrie-2026",
            "season-1",
        )

        find_date_fields(data)

    finally:
        await mc.close()


if __name__ == "__main__":
    asyncio.run(main())