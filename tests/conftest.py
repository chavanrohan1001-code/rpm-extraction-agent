import pytest

from agent.core.schedule import run_extraction
from tests import fakes


class World:
    """A source and the services around it, kept between runs."""

    def __init__(self, **settings):
        self.config = fakes.make_config(**settings)
        self.source = fakes.Source(self.config)
        self.output, self.state = fakes.Output(), fakes.State()
        self.tokens, self.clock = fakes.Tokens(), fakes.Clock()
        self.identities = fakes.Identities()

    def run(self):
        return run_extraction(self.config, self.source, self.output, self.state, self.tokens,
                              self.identities, self.clock.now, self.clock.slept.append)

    def checkpoint(self, table):
        return self.state.tables[table].checkpoint["v"]

    def matches(self, table):
        return self.output.current(table) == self.source.rows[table]


@pytest.fixture
def make_world():
    return World


@pytest.fixture
def world():
    return World()
