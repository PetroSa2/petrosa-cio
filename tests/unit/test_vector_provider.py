import pytest

from cio.core.vector import MockVectorClient
from cio.main import create_vector_client


def test_qdrant_provider_falls_back_to_mock(caplog):
    caplog.set_level("ERROR")

    client = create_vector_client("qdrant")

    assert isinstance(client, MockVectorClient)
    assert "VECTOR_PROVIDER=qdrant is not supported" in caplog.text


@pytest.mark.asyncio
async def test_mock_vector_storage_is_bounded():
    client = MockVectorClient()
    for i in range(3000):
        await client.upsert("s", {"n": i})

    assert len(client._storage) <= 1000
    assert client._storage[-1]["n"] == 2999
