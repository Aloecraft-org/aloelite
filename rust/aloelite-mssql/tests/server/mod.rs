//! The SQL Server the tests run on, and a database of it per store.

use aloelite_mssql::Session;

/// The server under test, when there is one.
pub fn url() -> Option<String> {
    std::env::var("ALOELITE_TEST_STORE")
        .ok()
        .filter(|url| aloelite_mssql::is_reference(url))
}

/// The reference of the store in `database` on the server under test.
pub fn reference(database: &str) -> String {
    let url = url().expect("checked by the test");
    let authority = url.find("://").expect("a URL") + 3;
    let path = url[authority..]
        .find('/')
        .map_or(url.len(), |n| authority + n);
    let query = url[path..].find('?').map_or(url.len(), |n| path + n);
    format!("{}/{database}{}", &url[..path], &url[query..])
}

pub fn admin(database: Option<&str>) -> Session {
    let url = match database {
        Some(database) => reference(database),
        None => url().expect("checked by the test"),
    };
    Session::connect(&url).expect("connect")
}

pub fn create_database(database: &str) {
    drop_database(database);
    admin(None)
        .batch(&format!("CREATE DATABASE [{database}]"))
        .expect("create database");
}

pub fn drop_database(database: &str) {
    // whoever is still in it is put out first
    let _ = admin(None).batch(&format!(
        "IF DB_ID('{database}') IS NOT NULL BEGIN \
         ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; \
         DROP DATABASE [{database}] END"
    ));
}
