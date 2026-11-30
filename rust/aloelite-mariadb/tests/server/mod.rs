//! The MariaDB server the tests run on, and a database of it per store.

use mysql::prelude::Queryable;

/// The server under test, when there is one.
pub fn url() -> Option<String> {
    std::env::var("ALOELITE_TEST_STORE")
        .ok()
        .filter(|url| aloelite_mariadb::is_reference(url))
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

pub fn admin(database: Option<&str>) -> mysql::Conn {
    let url = match database {
        Some(database) => reference(database),
        None => url().expect("checked by the test"),
    };
    mysql::Conn::new(aloelite_mariadb::options(&url).expect("a reference")).expect("connect")
}

pub fn create_database(database: &str) {
    drop_database(database);
    admin(None)
        .query_drop(format!("CREATE DATABASE `{database}`"))
        .expect("create database");
}

pub fn drop_database(database: &str) {
    let _ = admin(None).query_drop(format!("DROP DATABASE IF EXISTS `{database}`"));
}
