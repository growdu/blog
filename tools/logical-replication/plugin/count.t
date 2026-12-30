use strict;
use warnings;
use Test::More;
sub sql {
    my ($q) = @_;
    open my $p, '-|', 'psql','-XAtq','-v','ON_ERROR_STOP=1','-c',$q or die $!;
    local $/;
    my $out=<$p> // '';
    close($p) or die "psql failed";
    chomp $out;
    $out =~ s/\s+$//;
    return $out;
}
sql('CREATE TABLE foo(i int PRIMARY KEY);CREATE TABLE bar(i int PRIMARY KEY)');
sql("SELECT * FROM pg_create_logical_replication_slot('lab','lr_count')");
my $oid=sql("SELECT 'foo'::regclass::oid");
my $read="SELECT data FROM pg_logical_slot_get_changes('lab',NULL,NULL)";
is(sql('BEGIN; INSERT INTO foo VALUES (0); ROLLBACK'),'', 'rollback executed');
is(sql($read),'','no aborted change');
sql('BEGIN; INSERT INTO foo VALUES (1); SAVEPOINT s; INSERT INTO foo VALUES (2); ROLLBACK TO s; UPDATE foo SET i=3; DELETE FROM foo; COMMIT');
is(sql($read),'I=1 U=1 D=1','surviving changes only');
sql('INSERT INTO foo VALUES (4); INSERT INTO bar VALUES(5)');
is(sql("SELECT data FROM pg_logical_slot_peek_changes('lab',NULL,NULL,'only_oid','$oid')"),'I=1 U=0 D=0','relation filter');
is(sql($read),'I=2 U=0 D=0','peek preserves progress');
sql('INSERT INTO bar VALUES(6)');
is(sql("SELECT data FROM pg_logical_slot_get_changes('lab',NULL,NULL,'only_oid','$oid')"),'','no empty summary');
is(sql($read),'','consumed');
done_testing();
