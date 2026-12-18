#!/usr/local/cpanel/3rdparty/bin/perl
# Respaldo de Correo - pone la pantalla del plugin dentro del marco de WHM
# (encabezado y menu lateral) con la plantilla de WHM.
#
# Lo llama index.cgi: recibe la pantalla por la entrada estandar y escribe la pagina
# completa. Si algo falla, index.cgi muestra la pantalla sola.
use strict;
use warnings;
use lib '/usr/local/cpanel';
use Cpanel::Template ();
use Whostmgr::ACLS   ();

Whostmgr::ACLS::init_acls();

binmode STDIN;
binmode STDOUT;
my $pantalla = do { local $/; <STDIN> };

my ( $ok, $error ) = Cpanel::Template::process_template(
    'whostmgr',
    {
        'template_file'       => '/usr/local/cpanel/whostmgr/docroot/cgi/respaldo_correo/marco.tmpl',
        'print'               => 1,
        'respaldo_correo_app' => $pantalla,
    }
);
print STDERR ( $error // 'no se pudo procesar la plantilla de WHM' ), "\n" if !$ok;
exit( $ok ? 0 : 1 );
