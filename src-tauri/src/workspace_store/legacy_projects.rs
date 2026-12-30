//! 예전 프로젝트 정리(2026-12-14 점검 5단계 ②): 2026-11-19 이전에 데이터베이스를 섞어 둔 프로젝트와 DBMS를 모르는
//! 예전 ODBC 소스는 열리고 데이터도 남지만 분석하지 않는다. 지금의 연결 절차는 이런 상태를 만들지 못하므로
//! 저장 상태를 직접 만들어 확인한다.

use super::AppDatabase;
use crate::{
    data_source::{RelationalMetadata, SourceField},
    queryable::QueryableTable,
    WorkspaceAccessModel,
};
use uuid::Uuid;

struct Simulation {
    root: std::path::PathBuf,
    database: AppDatabase,
}

impl Simulation {
    fn open(name: &str) -> Self {
        let root = std::env::temp_dir().join(format!("aida-{name}-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Legacy".to_string(), WorkspaceAccessModel::Database).and_then(|_| database.create_tab(None)).unwrap();
        Self { root, database }
    }

    /// DSN 하나(처음일 때만)와 그 DSN의 테이블 하나를, 드라이버가 알려 준 DBMS 이름으로 저장한다(연결 검사 없이).
    fn add_odbc_table(&self, connection_id: &str, dsn: &str, dbms: &str, table: &str) {
        let connection = self.database.lock().unwrap();
        let (workspace_id, _) = AppDatabase::selected_workspace_access_model(&connection).unwrap();
        let saved: bool = connection
            .query_row("SELECT EXISTS(SELECT 1 FROM queryable_connections WHERE id = ?1)", [connection_id], |row| row.get(0))
            .unwrap();
        if !saved {
            AppDatabase::save_queryable_connection(&connection, connection_id, "ODBC", dsn).unwrap();
        }
        let source = AppDatabase::odbc_data_source_from_table(
            Uuid::new_v4().to_string(), workspace_id, connection_id.to_string(), dbms, table_named(table), "odbc_queryable",
        );
        AppDatabase::save_data_source(&connection, &source).unwrap();
    }

    fn ask(&self) -> Result<serde_json::Value, String> {
        let tab = self.database.snapshot().unwrap().selected_tab_id.unwrap();
        self.database.analysis_request(tab, "orders by month".to_string())
    }
}

impl Drop for Simulation {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn table_named(name: &str) -> QueryableTable {
    QueryableTable {
        name: name.to_string(),
        fields: vec![SourceField { name: "id".to_string(), data_type: "INTEGER".to_string() }],
        relational_metadata: RelationalMetadata {
            catalog: "sales".to_string(),
            schema: "public".to_string(),
            table: name.to_string(),
            primary_key: Vec::new(),
            foreign_keys: Vec::new(),
            indexes: Vec::new(),
        },
    }
}

#[test]
fn a_project_that_mixes_databases_is_not_asked_and_keeps_its_data() {
    let simulation = Simulation::open("legacy-mixed");
    simulation.add_odbc_table("connection-a", "Sales DSN", "PostgreSQL", "orders");
    simulation.add_odbc_table("connection-b", "Billing DSN", "PostgreSQL", "invoices");

    let refused = simulation.ask().unwrap_err();
    assert!(refused.contains("Sales DSN") && refused.contains("Billing DSN"), "names what is mixed: {refused}");
    assert!(refused.contains("new Project"), "says how to fix it: {refused}");
    assert_eq!(simulation.database.snapshot().unwrap().data_sources.len(), 2, "nothing is deleted");
}

#[test]
fn an_odbc_source_without_a_known_dbms_is_not_analyzed_until_reconnected() {
    let simulation = Simulation::open("legacy-odbc");
    simulation.add_odbc_table("connection-a", "Warehouse DSN", "Oracle", "orders");

    let refused = simulation.ask().unwrap_err();
    assert!(refused.contains("ODBC · sales.public.orders"), "names the source: {refused}");
    assert!(refused.contains("Reconnect it and choose its DBMS"), "says how to fix it: {refused}");
    assert!(!refused.contains("Warehouse DSN"), "the DSN stays out of the message: {refused}");
    assert_eq!(simulation.database.snapshot().unwrap().data_sources.len(), 1, "nothing is deleted");
}

#[test]
fn a_mixed_project_with_an_unknown_dbms_first_asks_to_reconnect_that_source() {
    // 두 제한이 함께 걸리면 다시 연결 안내가 먼저다: 나눈 뒤에야 다시 연결해야 한다는 것을 알게 되지 않고,
    // DSN도 안내에 들어가지 않는다.
    let simulation = Simulation::open("legacy-mixed-unknown");
    simulation.add_odbc_table("connection-a", "Sales DSN", "PostgreSQL", "orders");
    simulation.add_odbc_table("connection-b", "Warehouse DSN", "Oracle", "stock");

    let refused = simulation.ask().unwrap_err();
    assert!(refused.contains("ODBC · sales.public.stock") && refused.contains("Reconnect it and choose its DBMS"), "{refused}");
    assert!(!refused.contains("Sales DSN") && !refused.contains("Warehouse DSN"), "no DSN in the message: {refused}");
    assert_eq!(simulation.database.snapshot().unwrap().data_sources.len(), 2, "nothing is deleted");
}

#[test]
fn a_project_with_one_known_database_still_sends_its_dialect() {
    let simulation = Simulation::open("one-odbc");
    simulation.add_odbc_table("connection-a", "Sales DSN", "Microsoft SQL Server", "orders");
    simulation.add_odbc_table("connection-a", "Sales DSN", "Microsoft SQL Server", "customers");

    let request = simulation.ask().unwrap();
    let sources = request["sources"].as_array().unwrap();
    assert_eq!(sources.len(), 2, "two tables of one database are one target");
    for source in sources {
        assert_eq!(source["execution"]["dialect"], "sqlserver");
    }
}
