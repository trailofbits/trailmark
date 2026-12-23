"""Spring listener annotations on methods and their declaring classes."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_rabbit_handler_requires_its_own_listener_class(tmp_path: Path) -> None:
    (tmp_path / "Worker.java").write_text("""
import org.springframework.amqp.rabbit.annotation.RabbitListener;
import org.springframework.amqp.rabbit.annotation.RabbitHandler;

@RabbitListener(queues = "events")
class Worker {
    @RabbitHandler public void read(String value) {}
    @RabbitHandler(isDefault = true) public void fallback(Object value) {}
    @custom.RabbitHandler public void custom(String value) {}
    public void helper() {}
    class Nested {
        @RabbitHandler public void other(String value) {}
    }
}

class Neighbor {
    @RabbitHandler public void ignored(String value) {}
    @RabbitListener(queues = "logs") public void direct(String value) {}
}
""")
    (tmp_path / "External.java").write_text("""
import custom.RabbitListener;
import org.springframework.amqp.rabbit.annotation.RabbitHandler;
@RabbitListener class External {
    @RabbitHandler public void ignored(String value) {}
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="java")
    entries = engine.attack_surface()
    assert {e["node_id"] for e in entries} == {
        "Worker:Worker.read",
        "Worker:Worker.fallback",
        "Worker:Neighbor.direct",
    }
    assert {e["description"] for e in entries} == {"RabbitMQ listener"}
    assert {e["kind"] for e in entries} == {"third_party"}
    assert {e["trust_level"] for e in entries} == {"semi_trusted_external"}
    assert {e["asset_value"] for e in entries} == {"medium"}


def test_rabbit_listener_and_handler_resolve_kotlin_import_aliases(tmp_path: Path) -> None:
    (tmp_path / "Worker.kt").write_text("""
import org.springframework.amqp.rabbit.annotation.RabbitListener as Listen
import org.springframework.amqp.rabbit.annotation.RabbitHandler as Consume

@Listen(queues = ["events"])
class Worker {
    @Consume fun read(value: String) {}
    fun helper() {}
}

@Consume fun unrelated(value: String) {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="kotlin")
    assert [e["node_id"] for e in engine.attack_surface()] == ["Worker:Worker.read"]


def test_method_listeners_and_graphql_queries_keep_distinct_kinds(tmp_path: Path) -> None:
    (tmp_path / "Routes.java").write_text("""
import io.awspring.cloud.sqs.annotation.SqsListener;
import org.springframework.jms.annotation.JmsListener;
import org.springframework.graphql.data.method.annotation.QueryMapping;
class Routes {
    @JmsListener(destination = "updates") public void update(String event) {}
    @SqsListener("jobs") public void consume(String job) {}
    @QueryMapping @Authorized String status() { return ""; }
    @io.awspring.cloud.messaging.listener.annotation.SqsListener("orders")
    void processOrder(String order) {}
    @custom.SqsListener void local() {}
    void helper() {}
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="java")
    assert {e["node_id"]: (e["kind"], e["description"]) for e in engine.attack_surface()} == {
        "Routes:Routes.update": ("third_party", "JMS listener"),
        "Routes:Routes.processOrder": ("third_party", "SQS listener"),
        "Routes:Routes.consume": ("third_party", "SQS listener"),
        "Routes:Routes.status": ("api", "Spring GraphQL handler"),
    }
